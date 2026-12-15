"""DLQ safety consumer enforcing publish_seq and active-lease guards before marking failed."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Literal

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.logging import get_logger
from backend.shared.models import Job, WebhookDelivery
from backend.shared.schemas import JobQueueMessage, build_webhook_payload
from backend.sweeper.metrics import DLQ_MESSAGES_TOTAL

logger = get_logger(__name__)


class DLQSafetyProcessor:
    """Safely handles messages arriving in asr.dlq without ever killing a live job."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def process_dlq_message(
        self,
        message: JobQueueMessage,
        *,
        ack_fn: Callable[[], Awaitable[None]],
    ) -> Literal["failed", "stale_ignored"]:
        """Mark job failed only if publish_seq matches and no active lease is running, then ACK."""
        async with self._session_factory() as session:
            res = await session.execute(
                update(Job)
                .where(
                    Job.id == message.job_id,
                    Job.deleted_at.is_(None),
                    (Job.status.in_(("pending", "queued")))
                    | ((Job.status == "processing") & (Job.lease_expires_at < func.now())),
                    Job.publish_seq <= message.publish_seq,
                )
                .values(
                    status="failed",
                    locked_by=None,
                    lease_expires_at=None,
                    error_code="dead_lettered",
                    error_message="Job message exhausted RabbitMQ delivery limit and entered DLQ",
                    finished_at=func.now(),
                    updated_at=func.now(),
                )
                .returning(Job),
            )
            failed_job = res.scalar_one_or_none()

            if failed_job is not None:
                if failed_job.webhook_url:
                    assert failed_job.finished_at is not None
                    payload = build_webhook_payload(
                        job_id=failed_job.id,
                        status="failed",
                        created_at=failed_job.created_at,
                        finished_at=failed_job.finished_at,
                        duration_sec=failed_job.duration_sec,
                        detected_language=failed_job.detected_language,
                        error_code=failed_job.error_code,
                    )
                    session.add(
                        WebhookDelivery(
                            id=uuid.uuid4(),
                            job_id=failed_job.id,
                            url=failed_job.webhook_url,
                            payload_json=payload,
                            status="pending",
                            attempts=0,
                        ),
                    )
                await session.commit()
                DLQ_MESSAGES_TOTAL.labels(action="failed").inc()
                logger.warning(
                    "dlq_job_marked_failed",
                    job_id=str(message.job_id),
                    publish_seq=message.publish_seq,
                )
                outcome: Literal["failed", "stale_ignored"] = "failed"
            else:
                await session.rollback()
                DLQ_MESSAGES_TOTAL.labels(action="stale_ignored").inc()
                logger.info(
                    "dlq_stale_ignored",
                    job_id=str(message.job_id),
                    publish_seq=message.publish_seq,
                )
                outcome = "stale_ignored"

        await ack_fn()
        return outcome