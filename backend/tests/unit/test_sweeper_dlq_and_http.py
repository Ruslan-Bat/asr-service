"""Unit tests for Sweeper DLQSafetyProcessor guards and internal :8002 HTTP server."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.models import Job, WebhookDelivery
from backend.shared.schemas import JobQueueMessage
from backend.sweeper.dlq import DLQSafetyProcessor
from backend.sweeper.http_server import create_sweeper_http_app
from backend.tests.unit.conftest import pg_dialect


@dataclass
class _DLQStore:
    jobs: dict[uuid.UUID, Job] = field(default_factory=dict)
    webhooks: list[WebhookDelivery] = field(default_factory=list)


class _FakeResult:
    def __init__(self, row: Job | None) -> None:
        self._row = row

    def scalar_one_or_none(self) -> Job | None:
        return self._row


class _FakeDLQSession:
    def __init__(self, store: _DLQStore) -> None:
        self._store = store
        self._pending_webhooks: list[WebhookDelivery] = []

    async def __aenter__(self) -> _FakeDLQSession:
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
        params = dict(compiled.params)
        now = datetime.now(tz=UTC)

        job_id = params.get("id_1")
        msg_publish_seq = int(params["publish_seq_1"])
        job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
        if job is None or job.deleted_at is not None:
            return _FakeResult(None)

        eligible_status = job.status in {"pending", "queued"} or (
            job.status == "processing"
            and job.lease_expires_at is not None
            and job.lease_expires_at < now
        )
        if not eligible_status or job.publish_seq > msg_publish_seq:
            return _FakeResult(None)

        job.status = "failed"
        job.locked_by = None
        job.lease_expires_at = None
        job.error_code = str(params["error_code"])
        job.error_message = str(params["error_message"])
        job.finished_at = now
        job.updated_at = now
        return _FakeResult(job)


class _FakeSessionFactory:
    def __init__(self, store: _DLQStore) -> None:
        self._store = store

    def __call__(self) -> _FakeDLQSession:
        return _FakeDLQSession(self._store)


def _make_job(
    *,
    status: str,
    publish_seq: int,
    lease_offset_sec: int | None = None,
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
        file_size_bytes=256,
        s3_input_key=f"raw/2026/12/13/{job_id}/source",
        language="en",
        options_json={},
        webhook_url=webhook_url,
        publish_seq=publish_seq,
        retry_count=0,
        lease_recoveries=0,
        republish_count=0,
        delivery_attempts=1,
        locked_by="worker-1:1:aaaa" if status == "processing" else None,
        lease_expires_at=(
            now + timedelta(seconds=lease_offset_sec) if lease_offset_sec is not None else None
        ),
        created_at=now,
        updated_at=now,
    )


async def test_dlq_ignores_stale_publish_seq_and_active_lease_without_killing_live_job() -> None:
    # 1) Stale duplicate: job already republished to publish_seq=3, DLQ got publish_seq=1.
    republished_job = _make_job(status="queued", publish_seq=3)
    # 2) Live worker holds active lease even with matching publish_seq=2.
    live_processing_job = _make_job(status="processing", publish_seq=2, lease_offset_sec=120)
    # 3) Already completed job.
    completed_job = _make_job(status="completed", publish_seq=1)

    store = _DLQStore(
        jobs={
            republished_job.id: republished_job,
            live_processing_job.id: live_processing_job,
            completed_job.id: completed_job,
        },
    )
    processor = DLQSafetyProcessor(
        cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
    )

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    out_1 = await processor.process_dlq_message(
        JobQueueMessage(job_id=republished_job.id, publish_seq=1),
        ack_fn=ack,
    )
    out_2 = await processor.process_dlq_message(
        JobQueueMessage(job_id=live_processing_job.id, publish_seq=2),
        ack_fn=ack,
    )
    out_3 = await processor.process_dlq_message(
        JobQueueMessage(job_id=completed_job.id, publish_seq=1),
        ack_fn=ack,
    )

    assert (out_1, out_2, out_3) == ("stale_ignored", "stale_ignored", "stale_ignored")
    assert acks == 3
    assert republished_job.status == "queued"
    assert live_processing_job.status == "processing"
    assert live_processing_job.locked_by == "worker-1:1:aaaa"
    assert completed_job.status == "completed"
    assert store.webhooks == []


async def test_dlq_marks_current_queued_or_expired_lease_job_failed_with_webhook() -> None:
    queued_dead = _make_job(status="queued", publish_seq=2)
    expired_dead = _make_job(status="processing", publish_seq=2, lease_offset_sec=-15)
    store = _DLQStore(jobs={queued_dead.id: queued_dead, expired_dead.id: expired_dead})
    processor = DLQSafetyProcessor(
        cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
    )

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    out_q = await processor.process_dlq_message(
        JobQueueMessage(job_id=queued_dead.id, publish_seq=2),
        ack_fn=ack,
    )
    out_e = await processor.process_dlq_message(
        JobQueueMessage(job_id=expired_dead.id, publish_seq=2),
        ack_fn=ack,
    )

    assert (out_q, out_e) == ("failed", "failed")
    assert acks == 2
    assert queued_dead.status == "failed"
    assert queued_dead.error_code == "dead_lettered"
    assert expired_dead.status == "failed"
    assert expired_dead.error_code == "dead_lettered"
    assert expired_dead.locked_by is None
    assert len(store.webhooks) == 2
    assert all(wh.payload_json["error_code"] == "dead_lettered" for wh in store.webhooks)


async def test_sweeper_http_health_and_metrics_endpoints() -> None:
    async def ok_check() -> bool:
        return True

    async def fail_check() -> bool:
        return False

    app_ok = create_sweeper_http_app(
        db_health_fn=ok_check,
        s3_health_fn=ok_check,
        rmq_health_fn=ok_check,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_ok),
        base_url="http://test",
    ) as client:
        live = await client.get("/health/live")
        assert live.status_code == 200

        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {
            "status": "ok",
            "checks": {"postgres": "ok", "s3": "ok", "rabbitmq": "ok"},
        }

        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        body = metrics_resp.text
        assert "asr_sweeper_recovered_jobs_total" in body
        assert "asr_sweeper_republish_limit_exceeded_total" in body
        assert "asr_sweeper_s3_deleted_objects_total" in body
        assert "asr_sweeper_webhooks_total" in body
        assert "asr_dlq_messages_total" in body

    app_degraded = create_sweeper_http_app(
        db_health_fn=ok_check,
        s3_health_fn=ok_check,
        rmq_health_fn=fail_check,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_degraded),
        base_url="http://test",
    ) as client:
        ready_bad = await client.get("/health/ready")
        assert ready_bad.status_code == 503
        assert ready_bad.json()["checks"]["rabbitmq"] == "error"