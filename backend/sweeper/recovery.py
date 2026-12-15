"""Job recovery loop: pending re-enqueue, queued republish/limit, and expired lease recovery."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal, Protocol

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import Job, WebhookDelivery
from backend.shared.rabbitmq import ASR_JOBS_QUEUE
from backend.shared.schemas import build_webhook_payload
from backend.sweeper.locks import LOCK_JOB_RECOVERY, DedicatedAdvisoryLock
from backend.sweeper.metrics import (
    SWEEPER_RECOVERED_JOBS_TOTAL,
    SWEEPER_REPUBLISH_LIMIT_EXCEEDED_TOTAL,
)

logger = get_logger(__name__)

_RECOVERY_BATCH_LIMIT = 100


class SweeperRabbitClient(Protocol):
    """Minimal RabbitMQ interface required by the job recovery loop."""

    async def publish_job(self, job_id: uuid.UUID, publish_seq: int) -> None: ...

    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int: ...


@dataclass(frozen=True, slots=True)
class RecoverySweepStats:
    """Counts of actions taken in one job recovery sweep."""

    lock_acquired: bool = False
    pending_recovered: int = 0
    queued_republished: int = 0
    queued_failed_limit: int = 0
    lease_requeued: int = 0
    lease_failed_limit: int = 0


def _append_failure_webhook(session: AsyncSession, job: Job) -> None:
    if not job.webhook_url:
        return
    assert job.finished_at is not None
    payload = build_webhook_payload(
        job_id=job.id,
        status="failed",
        created_at=job.created_at,
        finished_at=job.finished_at,
        duration_sec=job.duration_sec,
        detected_language=job.detected_language,
        error_code=job.error_code,
    )
    session.add(
        WebhookDelivery(
            id=uuid.uuid4(),
            job_id=job.id,
            url=job.webhook_url,
            payload_json=payload,
            status="pending",
            attempts=0,
        ),
    )


class JobRecoveryRunner:
    """Recovers stuck pending, queued, and expired-lease processing jobs under an advisory lock."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        rabbitmq_client: SweeperRabbitClient,
        advisory_lock: DedicatedAdvisoryLock,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._rmq = rabbitmq_client
        self._advisory_lock = advisory_lock

    async def run_once(self) -> RecoverySweepStats:
        """Execute one full recovery sweep if the dedicated advisory lock is acquired."""
        async with self._advisory_lock.acquire(LOCK_JOB_RECOVERY) as acquired:
            if not acquired:
                logger.debug("sweeper_recovery_lock_busy")
                return RecoverySweepStats(lock_acquired=False)

            pending_recovered = await self._recover_stale_pending()
            queued_republished, queued_failed_limit = await self._recover_stale_queued()
            lease_requeued, lease_failed_limit = await self._recover_expired_leases()

            return RecoverySweepStats(
                lock_acquired=True,
                pending_recovered=pending_recovered,
                queued_republished=queued_republished,
                queued_failed_limit=queued_failed_limit,
                lease_requeued=lease_requeued,
                lease_failed_limit=lease_failed_limit,
            )

    async def _recover_stale_pending(self) -> int:
        pending_interval = text("make_interval(secs => :sec)").bindparams(
            sec=self._settings.pending_stale_sec,
        )
        async with self._session_factory() as session:
            rows_res = await session.execute(
                select(Job.id, Job.publish_seq)
                .where(
                    Job.deleted_at.is_(None),
                    Job.status == "pending",
                    Job.updated_at < func.now() - pending_interval,
                )
                .order_by(Job.updated_at.asc())
                .limit(_RECOVERY_BATCH_LIMIT),
            )
            candidates = list(rows_res.all())

        recovered = 0
        for job_id, publish_seq in candidates:
            try:
                await self._rmq.publish_job(job_id, int(publish_seq))
            except Exception as exc:
                logger.warning(
                    "sweeper_pending_publish_failed",
                    job_id=str(job_id),
                    error=str(exc),
                )
                continue

            async with self._session_factory() as session:
                upd_res = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.status == "pending",
                        Job.deleted_at.is_(None),
                    )
                    .values(
                        status="queued",
                        last_published_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(Job.id),
                )
                if upd_res.scalar_one_or_none() is not None:
                    await session.commit()
                    recovered += 1
                    SWEEPER_RECOVERED_JOBS_TOTAL.labels(from_status="pending").inc()
                    logger.info("sweeper_recovered_pending_job", job_id=str(job_id))
                else:
                    await session.rollback()

        return recovered

    async def _recover_stale_queued(self) -> tuple[int, int]:
        try:
            queue_depth = await self._rmq.get_queue_depth(ASR_JOBS_QUEUE)
        except Exception as exc:
            logger.warning("sweeper_queue_depth_check_failed", error=str(exc))
            return 0, 0

        stale_threshold_sec = (
            self._settings.queued_stale_sec
            if queue_depth == 0
            else self._settings.queued_hard_stale_sec
        )
        stale_interval = text("make_interval(secs => :sec)").bindparams(sec=stale_threshold_sec)

        async with self._session_factory() as session:
            rows_res = await session.execute(
                select(Job.id, Job.republish_count)
                .where(
                    Job.deleted_at.is_(None),
                    Job.status == "queued",
                    func.coalesce(Job.last_published_at, Job.updated_at)
                    < func.now() - stale_interval,
                )
                .order_by(Job.updated_at.asc())
                .limit(_RECOVERY_BATCH_LIMIT),
            )
            candidates = list(rows_res.all())

        republished = 0
        failed_limit = 0
        max_rep = self._settings.max_republish_count

        for job_id, republish_count in candidates:
            if int(republish_count) < max_rep:
                async with self._session_factory() as session:
                    upd_res = await session.execute(
                        update(Job)
                        .where(
                            Job.id == job_id,
                            Job.status == "queued",
                            Job.deleted_at.is_(None),
                            Job.republish_count < max_rep,
                        )
                        .values(
                            publish_seq=Job.publish_seq + 1,
                            republish_count=Job.republish_count + 1,
                            last_published_at=func.now(),
                            updated_at=func.now(),
                        )
                        .returning(Job.publish_seq),
                    )
                    new_seq = upd_res.scalar_one_or_none()
                    if new_seq is None:
                        await session.rollback()
                        continue
                    await session.commit()

                try:
                    await self._rmq.publish_job(job_id, int(new_seq))
                except Exception as exc:
                    logger.warning(
                        "sweeper_queued_republish_failed",
                        job_id=str(job_id),
                        publish_seq=int(new_seq),
                        error=str(exc),
                    )
                    continue

                republished += 1
                SWEEPER_RECOVERED_JOBS_TOTAL.labels(from_status="queued").inc()
                logger.info(
                    "sweeper_republished_queued_job",
                    job_id=str(job_id),
                    publish_seq=int(new_seq),
                    queue_depth=queue_depth,
                )
            else:
                marked = await self._fail_with_guard(
                    job_id=job_id,
                    error_code="republish_limit_exceeded",
                    error_message=(
                        f"Job exceeded maximum queued republish limit ({max_rep})"
                    ),
                    limit_kind="republish",
                )
                if marked:
                    failed_limit += 1
                    SWEEPER_REPUBLISH_LIMIT_EXCEEDED_TOTAL.inc()
                    logger.warning(
                        "sweeper_republish_limit_exceeded",
                        job_id=str(job_id),
                        max_republish_count=max_rep,
                    )

        return republished, failed_limit

    async def _recover_expired_leases(self) -> tuple[int, int]:
        async with self._session_factory() as session:
            rows_res = await session.execute(
                select(Job.id, Job.lease_recoveries)
                .where(
                    Job.deleted_at.is_(None),
                    Job.status == "processing",
                    Job.lease_expires_at < func.now(),
                )
                .order_by(Job.lease_expires_at.asc())
                .limit(_RECOVERY_BATCH_LIMIT),
            )
            candidates = list(rows_res.all())

        requeued = 0
        failed_limit = 0
        max_lr = self._settings.max_lease_recoveries

        for job_id, lease_recoveries in candidates:
            if int(lease_recoveries) < max_lr:
                async with self._session_factory() as session:
                    upd_res = await session.execute(
                        update(Job)
                        .where(
                            Job.id == job_id,
                            Job.deleted_at.is_(None),
                            Job.status == "processing",
                            Job.lease_expires_at < func.now(),
                            Job.lease_recoveries < max_lr,
                        )
                        .values(
                            status="queued",
                            locked_by=None,
                            lease_expires_at=None,
                            lease_recoveries=Job.lease_recoveries + 1,
                            publish_seq=Job.publish_seq + 1,
                            last_published_at=func.now(),
                            updated_at=func.now(),
                        )
                        .returning(Job.publish_seq),
                    )
                    new_seq = upd_res.scalar_one_or_none()
                    if new_seq is None:
                        await session.rollback()
                        continue
                    await session.commit()

                try:
                    await self._rmq.publish_job(job_id, int(new_seq))
                except Exception as exc:
                    logger.warning(
                        "sweeper_lease_republish_failed",
                        job_id=str(job_id),
                        publish_seq=int(new_seq),
                        error=str(exc),
                    )
                    continue

                requeued += 1
                SWEEPER_RECOVERED_JOBS_TOTAL.labels(from_status="processing").inc()
                logger.info(
                    "sweeper_recovered_expired_lease",
                    job_id=str(job_id),
                    publish_seq=int(new_seq),
                )
            else:
                marked = await self._fail_with_guard(
                    job_id=job_id,
                    error_code="max_lease_recoveries_exceeded",
                    error_message=(
                        f"Job exceeded maximum expired lease recoveries ({max_lr})"
                    ),
                    limit_kind="lease",
                )
                if marked:
                    failed_limit += 1
                    SWEEPER_RECOVERED_JOBS_TOTAL.labels(from_status="processing_failed").inc()
                    logger.warning(
                        "sweeper_lease_recoveries_exceeded",
                        job_id=str(job_id),
                        max_lease_recoveries=max_lr,
                    )

        return requeued, failed_limit

    async def _fail_with_guard(
        self,
        *,
        job_id: uuid.UUID,
        error_code: str,
        error_message: str,
        limit_kind: Literal["republish", "lease"],
    ) -> bool:
        """Transition stuck/expired job to failed with mandatory guard against live leases."""
        async with self._session_factory() as session:
            extra_condition = (
                Job.republish_count >= self._settings.max_republish_count
                if limit_kind == "republish"
                else Job.lease_recoveries >= self._settings.max_lease_recoveries
            )
            upd_res = await session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.deleted_at.is_(None),
                    (Job.status.in_(("pending", "queued")))
                    | ((Job.status == "processing") & (Job.lease_expires_at < func.now())),
                    extra_condition,
                )
                .values(
                    status="failed",
                    locked_by=None,
                    lease_expires_at=None,
                    error_code=error_code,
                    error_message=error_message,
                    finished_at=func.now(),
                    updated_at=func.now(),
                )
                .returning(Job),
            )
            failed_job = upd_res.scalar_one_or_none()
            if failed_job is None:
                await session.rollback()
                return False
            _append_failure_webhook(session, failed_job)
            await session.commit()
            return True