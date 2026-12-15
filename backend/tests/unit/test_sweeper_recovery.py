"""Unit tests for Sweeper JobRecoveryRunner (pending, queued depth/limits, expired leases)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.models import Job, WebhookDelivery
from backend.shared.rabbitmq import ASR_JOBS_QUEUE
from backend.sweeper.locks import DedicatedAdvisoryLock
from backend.sweeper.recovery import JobRecoveryRunner
from backend.tests.unit.conftest import pg_dialect


@dataclass
class _RecoveryStore:
    jobs: dict[uuid.UUID, Job] = field(default_factory=dict)
    webhooks: list[WebhookDelivery] = field(default_factory=list)


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeRecoverySession:
    def __init__(self, store: _RecoveryStore) -> None:
        self._store = store
        self._pending_webhooks: list[WebhookDelivery] = []

    async def __aenter__(self) -> _FakeRecoverySession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, WebhookDelivery):
            self._pending_webhooks.append(obj)

    async def commit(self) -> None:
        self._store.webhooks.extend(self._pending_webhooks)
        self._pending_webhooks.clear()

    async def rollback(self) -> None:
        self._pending_webhooks.clear()

    async def execute(self, statement: Any) -> _FakeResult:
        compiled = statement.compile(dialect=pg_dialect())
        sql_norm = " ".join(str(compiled).upper().split())
        params = dict(compiled.params)
        now = datetime.now(tz=UTC)

        if sql_norm.startswith("SELECT JOBS.ID, JOBS.PUBLISH_SEQ"):
            stale_sec = int(params["sec"])
            cutoff = now - timedelta(seconds=stale_sec)
            matches = [
                (job.id, job.publish_seq)
                for job in self._store.jobs.values()
                if job.deleted_at is None and job.status == "pending" and job.updated_at < cutoff
            ]
            return _FakeResult(matches)

        if sql_norm.startswith("SELECT JOBS.ID, JOBS.REPUBLISH_COUNT"):
            stale_sec = int(params["sec"])
            cutoff = now - timedelta(seconds=stale_sec)
            matches = [
                (job.id, job.republish_count)
                for job in self._store.jobs.values()
                if job.deleted_at is None
                and job.status == "queued"
                and (job.last_published_at or job.updated_at) < cutoff
            ]
            return _FakeResult(matches)

        if sql_norm.startswith("SELECT JOBS.ID, JOBS.LEASE_RECOVERIES"):
            matches = [
                (job.id, job.lease_recoveries)
                for job in self._store.jobs.values()
                if job.deleted_at is None
                and job.status == "processing"
                and job.lease_expires_at is not None
                and job.lease_expires_at < now
            ]
            return _FakeResult(matches)

        if sql_norm.startswith("UPDATE JOBS"):
            set_clause = sql_norm.split(" WHERE ", 1)[0]
            job_id = params.get("id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            if job is None or job.deleted_at is not None:
                return _FakeResult([])

            # pending -> queued
            if (
                params.get("status") == "queued"
                and "LEASE_RECOVERIES" not in set_clause
                and "REPUBLISH_COUNT" not in set_clause
            ):
                if job.status != "pending":
                    return _FakeResult([])
                job.status = "queued"
                job.last_published_at = now
                job.updated_at = now
                return _FakeResult([job.id])

            # queued -> queued (republish)
            if "REPUBLISH_COUNT" in set_clause:
                raw_max_rep = params.get("republish_count_2", params.get("republish_count_1"))
                max_rep = int(raw_max_rep) if raw_max_rep is not None else 5
                if job.status != "queued" or job.republish_count >= max_rep:
                    return _FakeResult([])
                job.publish_seq += 1
                job.republish_count += 1
                job.last_published_at = now
                job.updated_at = now
                return _FakeResult([job.publish_seq])

            # processing (expired lease) -> queued
            if params.get("status") == "queued" and "LEASE_RECOVERIES" in set_clause:
                raw_max_lr = params.get("lease_recoveries_2", params.get("lease_recoveries_1"))
                max_lr = int(raw_max_lr) if raw_max_lr is not None else 3
                if (
                    job.status != "processing"
                    or job.lease_expires_at is None
                    or job.lease_expires_at >= now
                    or job.lease_recoveries >= max_lr
                ):
                    return _FakeResult([])
                job.status = "queued"
                job.locked_by = None
                job.lease_expires_at = None
                job.lease_recoveries += 1
                job.publish_seq += 1
                job.last_published_at = now
                job.updated_at = now
                return _FakeResult([job.publish_seq])

            # Terminal fail with live-lease guard
            if params.get("status") == "failed":
                live_processing = job.status == "processing" and (
                    job.lease_expires_at is None or job.lease_expires_at >= now
                )
                if job.status not in {"pending", "queued", "processing"} or live_processing:
                    return _FakeResult([])

                if "REPUBLISH_COUNT >=" in sql_norm:
                    if job.republish_count < int(params["republish_count_1"]):
                        return _FakeResult([])
                elif "LEASE_RECOVERIES >=" in sql_norm and (
                    job.lease_recoveries < int(params["lease_recoveries_1"])
                ):
                    return _FakeResult([])

                job.status = "failed"
                job.locked_by = None
                job.lease_expires_at = None
                job.error_code = params.get("error_code")
                job.error_message = params.get("error_message")
                job.finished_at = now
                job.updated_at = now
                return _FakeResult([job])

        return _FakeResult([])


class _FakeSessionFactory:
    def __init__(self, store: _RecoveryStore) -> None:
        self._store = store

    def __call__(self) -> _FakeRecoverySession:
        return _FakeRecoverySession(self._store)


class _FakeAdvisoryLock:
    def __init__(self, *, acquired: bool = True) -> None:
        self._acquired = acquired
        self.acquired_lock_ids: list[int] = []

    @asynccontextmanager
    async def acquire(self, lock_id: int) -> AsyncIterator[bool]:
        self.acquired_lock_ids.append(lock_id)
        yield self._acquired


class _FakeSweeperRabbit:
    def __init__(self, *, queue_depth: int = 0) -> None:
        self.queue_depth = queue_depth
        self.published: list[tuple[uuid.UUID, int]] = []

    async def publish_job(self, job_id: uuid.UUID, publish_seq: int) -> None:
        self.published.append((job_id, publish_seq))

    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int:
        return self.queue_depth


def _make_job(
    *,
    status: str,
    updated_ago_sec: int = 0,
    last_published_ago_sec: int | None = None,
    lease_offset_sec: int | None = None,
    republish_count: int = 0,
    lease_recoveries: int = 0,
    publish_seq: int = 1,
    webhook_url: str | None = "https://hooks.example.com/asr",
) -> Job:
    now = datetime.now(tz=UTC)
    job_id = uuid.uuid4()
    return Job(
        id=job_id,
        user_id="alice",
        api_key_id=None,
        status=status,
        original_filename="clip.wav",
        content_type="audio/wav",
        file_size_bytes=512,
        s3_input_key=f"raw/2026/12/13/{job_id}/source",
        language="en",
        options_json={"vad_filter": True, "word_timestamps": False, "initial_prompt": None},
        webhook_url=webhook_url,
        publish_seq=publish_seq,
        retry_count=0,
        lease_recoveries=lease_recoveries,
        republish_count=republish_count,
        delivery_attempts=0,
        locked_by="worker-1:1:abcd" if status == "processing" else None,
        lease_expires_at=(
            now + timedelta(seconds=lease_offset_sec) if lease_offset_sec is not None else None
        ),
        last_published_at=(
            now - timedelta(seconds=last_published_ago_sec)
            if last_published_ago_sec is not None
            else None
        ),
        created_at=now - timedelta(seconds=updated_ago_sec),
        updated_at=now - timedelta(seconds=updated_ago_sec),
    )


async def test_recovery_skips_when_advisory_lock_busy() -> None:
    job = _make_job(status="pending", updated_ago_sec=120)
    store = _RecoveryStore(jobs={job.id: job})
    rmq = _FakeSweeperRabbit(queue_depth=0)
    runner = JobRecoveryRunner(
        settings=Settings(pending_stale_sec=60),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        rabbitmq_client=rmq,
        advisory_lock=cast(DedicatedAdvisoryLock, _FakeAdvisoryLock(acquired=False)),
    )

    stats = await runner.run_once()
    assert stats.lock_acquired is False
    assert job.status == "pending"
    assert rmq.published == []


async def test_recovery_does_not_duplicate_queued_job_when_queue_depth_positive() -> None:
    # Queued 10 minutes ago (> QUEUED_STALE_SEC=300, < QUEUED_HARD_STALE_SEC=14400).
    queued_normal = _make_job(status="queued", last_published_ago_sec=600, updated_ago_sec=600)
    # Queued 5 hours ago (> QUEUED_HARD_STALE_SEC=14400) -> recovered even with depth > 0.
    queued_hard_stale = _make_job(
        status="queued",
        last_published_ago_sec=18_000,
        updated_ago_sec=18_000,
    )
    store = _RecoveryStore(
        jobs={queued_normal.id: queued_normal, queued_hard_stale.id: queued_hard_stale}
    )
    rmq = _FakeSweeperRabbit(queue_depth=5)
    runner = JobRecoveryRunner(
        settings=Settings(
            queued_stale_sec=300, queued_hard_stale_sec=14_400, max_republish_count=5
        ),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        rabbitmq_client=rmq,
        advisory_lock=cast(DedicatedAdvisoryLock, _FakeAdvisoryLock(acquired=True)),
    )

    stats = await runner.run_once()
    assert stats.lock_acquired is True
    assert stats.queued_republished == 1
    assert queued_normal.publish_seq == 1
    assert queued_normal.republish_count == 0
    assert queued_hard_stale.publish_seq == 2
    assert queued_hard_stale.republish_count == 1
    assert rmq.published == [(queued_hard_stale.id, 2)]


async def test_recovery_handles_pending_queued_republish_limit_and_expired_leases() -> None:
    stale_pending = _make_job(status="pending", updated_ago_sec=90)
    fresh_pending = _make_job(status="pending", updated_ago_sec=10)
    queued_repub = _make_job(
        status="queued",
        last_published_ago_sec=400,
        updated_ago_sec=400,
        republish_count=2,
        publish_seq=3,
    )
    queued_limit = _make_job(
        status="queued",
        last_published_ago_sec=400,
        updated_ago_sec=400,
        republish_count=5,
        publish_seq=6,
    )
    expired_requeue = _make_job(
        status="processing",
        lease_offset_sec=-30,
        lease_recoveries=1,
        publish_seq=2,
    )
    expired_limit = _make_job(
        status="processing",
        lease_offset_sec=-30,
        lease_recoveries=3,
        publish_seq=4,
    )
    active_lease = _make_job(
        status="processing",
        lease_offset_sec=120,
        lease_recoveries=3,
        publish_seq=4,
    )

    store = _RecoveryStore(
        jobs={
            j.id: j
            for j in (
                stale_pending,
                fresh_pending,
                queued_repub,
                queued_limit,
                expired_requeue,
                expired_limit,
                active_lease,
            )
        },
    )
    rmq = _FakeSweeperRabbit(queue_depth=0)
    runner = JobRecoveryRunner(
        settings=Settings(
            pending_stale_sec=60,
            queued_stale_sec=300,
            max_republish_count=5,
            max_lease_recoveries=3,
        ),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        rabbitmq_client=rmq,
        advisory_lock=cast(DedicatedAdvisoryLock, _FakeAdvisoryLock(acquired=True)),
    )

    stats = await runner.run_once()
    assert stats.lock_acquired is True
    assert stats.pending_recovered == 1
    assert stats.queued_republished == 1
    assert stats.queued_failed_limit == 1
    assert stats.lease_requeued == 1
    assert stats.lease_failed_limit == 1

    # Pending assertions
    assert stale_pending.status == "queued"
    assert fresh_pending.status == "pending"

    # Queued republish & terminal republish_limit_exceeded assertions
    assert queued_repub.status == "queued"
    assert queued_repub.publish_seq == 4
    assert queued_repub.republish_count == 3

    assert queued_limit.status == "failed"
    assert queued_limit.error_code == "republish_limit_exceeded"
    assert queued_limit.finished_at is not None

    # Expired lease assertions
    assert expired_requeue.status == "queued"
    assert expired_requeue.locked_by is None
    assert expired_requeue.lease_expires_at is None
    assert expired_requeue.lease_recoveries == 2
    assert expired_requeue.publish_seq == 3

    assert expired_limit.status == "failed"
    assert expired_limit.error_code == "max_lease_recoveries_exceeded"
    assert expired_limit.locked_by is None

    # Live lease untouched
    assert active_lease.status == "processing"
    assert active_lease.locked_by == "worker-1:1:abcd"

    # Published messages match recovered/republished jobs
    assert set(rmq.published) == {
        (stale_pending.id, 1),
        (queued_repub.id, 4),
        (expired_requeue.id, 3),
    }

    # Both terminal failures emitted outbox webhooks
    webhook_errors = {wh.job_id: wh.payload_json["error_code"] for wh in store.webhooks}
    assert webhook_errors == {
        queued_limit.id: "republish_limit_exceeded",
        expired_limit.id: "max_lease_recoveries_exceeded",
    }
