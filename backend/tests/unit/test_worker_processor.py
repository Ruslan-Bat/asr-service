"""Unit tests for WorkerJobProcessor state machine, lease heartbeat, hang guard, outage, and OOM."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from botocore.exceptions import EndpointConnectionError
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.models import Job, WebhookDelivery
from backend.shared.schemas import JobQueueMessage
from backend.tests.unit.conftest import pg_dialect
from backend.worker.engine import (
    CudaOomError,
    MockASREngine,
    TranscriptionResult,
)
from backend.worker.media import MediaProcessingError
from backend.worker.processor import (
    DependencyOutageExitError,
    WorkerJobProcessor,
    generate_worker_id,
)


@dataclass
class _WorkerStore:
    jobs: dict[uuid.UUID, Job] = field(default_factory=dict)
    webhooks: list[WebhookDelivery] = field(default_factory=list)
    fail_db_calls_remaining: int = 0
    fail_lease_renew: bool = False


class _FakeWorkerResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeWorkerSession:
    def __init__(self, store: _WorkerStore) -> None:
        self._store = store
        self._pending_webhooks: list[WebhookDelivery] = []

    async def __aenter__(self) -> _FakeWorkerSession:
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

    async def execute(self, statement: Any) -> _FakeWorkerResult:
        if self._store.fail_db_calls_remaining > 0:
            self._store.fail_db_calls_remaining -= 1
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

        compiled = statement.compile(dialect=pg_dialect())
        sql_upper = str(compiled).lstrip().upper()
        params = dict(compiled.params)
        now = datetime.now(tz=UTC)

        if sql_upper.startswith("SELECT 1"):
            return _FakeWorkerResult([1])

        if sql_upper.startswith("SELECT JOBS.ID FROM JOBS"):
            job_id = params.get("id_1")
            max_lr = int(params.get("lease_recoveries_1", 3))
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            if (
                job is not None
                and job.deleted_at is None
                and job.status == "processing"
                and job.lease_expires_at is not None
                and job.lease_expires_at < now
                and job.lease_recoveries >= max_lr
            ):
                return _FakeWorkerResult([job.id])
            return _FakeWorkerResult([])

        if sql_upper.startswith("SELECT JOBS."):
            job_id = params.get("id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            return _FakeWorkerResult([job] if job is not None else [])

        if sql_upper.startswith("UPDATE JOBS"):
            set_clause = sql_upper.split(" WHERE ", 1)[0]
            job_id = params.get("id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            if job is None:
                return _FakeWorkerResult([])

            # 1) Lease renewal heartbeat
            if (
                "LEASE_EXPIRES_AT" in set_clause
                and "STATUS" not in set_clause
                and "DELIVERY_ATTEMPTS" not in set_clause
            ):
                worker_id = params.get("locked_by_1")
                if (
                    self._store.fail_lease_renew
                    or job.status != "processing"
                    or job.locked_by != worker_id
                ):
                    return _FakeWorkerResult([])
                lease_sec = int(params.get("lease_sec", 180))
                job.lease_expires_at = now + timedelta(seconds=lease_sec)
                job.updated_at = now
                return _FakeWorkerResult([job.id])

            # 2) Acquire pending/queued -> processing
            if params.get("status") == "processing" and "IN (" in sql_upper:
                if job.deleted_at is None and job.status in {"pending", "queued"}:
                    lease_sec = int(params.get("lease_sec", 180))
                    job.status = "processing"
                    job.locked_by = str(params["locked_by"])
                    job.lease_expires_at = now + timedelta(seconds=lease_sec)
                    if job.started_at is None:
                        job.started_at = now
                    job.republish_count = 0
                    job.delivery_attempts += 1
                    job.updated_at = now
                    return _FakeWorkerResult([job])
                return _FakeWorkerResult([])

            # 3) Acquire expired lease processing -> processing
            if "LEASE_RECOVERIES" in set_clause:
                raw_max_lr = params.get("lease_recoveries_2", params.get("lease_recoveries_1"))
                max_lr = int(raw_max_lr) if raw_max_lr is not None else 3
                if (
                    job.deleted_at is None
                    and job.status == "processing"
                    and job.lease_expires_at is not None
                    and job.lease_expires_at < now
                    and job.lease_recoveries < max_lr
                ):
                    lease_sec = int(params.get("lease_sec", 180))
                    job.locked_by = str(params["locked_by"])
                    job.lease_expires_at = now + timedelta(seconds=lease_sec)
                    job.lease_recoveries += 1
                    job.republish_count = 0
                    job.delivery_attempts += 1
                    job.updated_at = now
                    return _FakeWorkerResult([job])
                return _FakeWorkerResult([])

            # 4) Transition processing -> completed
            if params.get("status") == "completed":
                worker_id = params.get("locked_by_1")
                if job.status != "processing" or job.locked_by != worker_id:
                    return _FakeWorkerResult([])
                job.status = "completed"
                job.locked_by = None
                job.lease_expires_at = None
                job.detected_language = params.get("detected_language")
                job.language_probability = params.get("language_probability")
                job.duration_sec = params.get("duration_sec")
                job.processing_time_sec = params.get("processing_time_sec")
                job.result_text = params.get("result_text")
                job.result_segments = params.get("result_segments")
                job.error_code = None
                job.error_message = None
                job.finished_at = now
                job.updated_at = now
                return _FakeWorkerResult([job])

            # 5) Transition processing -> queued (retry)
            if params.get("status") == "queued" and "RETRY_COUNT" in set_clause:
                worker_id = params.get("locked_by_1")
                if job.status != "processing" or job.locked_by != worker_id:
                    return _FakeWorkerResult([])
                job.status = "queued"
                job.locked_by = None
                job.lease_expires_at = None
                job.retry_count += 1
                job.publish_seq += 1
                job.last_published_at = now
                job.updated_at = now
                return _FakeWorkerResult([(job.publish_seq, job.retry_count)])

            # 6) Transition -> failed (either owner or expired max_lease_recoveries)
            if params.get("status") == "failed":
                if params.get("error_code") == "max_lease_recoveries_exceeded":
                    max_lr = int(params.get("lease_recoveries_1", 3))
                    if (
                        job.deleted_at is not None
                        or job.status != "processing"
                        or job.lease_expires_at is None
                        or job.lease_expires_at >= now
                        or job.lease_recoveries < max_lr
                    ):
                        return _FakeWorkerResult([])
                else:
                    worker_id = params.get("locked_by_1")
                    if job.status != "processing" or job.locked_by != worker_id:
                        return _FakeWorkerResult([])

                job.status = "failed"
                job.locked_by = None
                job.lease_expires_at = None
                job.error_code = params.get("error_code")
                job.error_message = params.get("error_message")
                job.finished_at = now
                job.updated_at = now
                return _FakeWorkerResult([job])

        return _FakeWorkerResult([])


class _FakeSessionFactory:
    def __init__(self, store: _WorkerStore) -> None:
        self._store = store

    def __call__(self) -> _FakeWorkerSession:
        return _FakeWorkerSession(self._store)


class _FakeWorkerS3:
    def __init__(
        self,
        *,
        fail_download_times: int = 0,
        fail_head_times: int = 0,
        always_outage: bool = False,
    ) -> None:
        self.fail_download_times = fail_download_times
        self.fail_head_times = fail_head_times
        self.always_outage = always_outage
        self.download_calls = 0
        self.head_calls = 0

    async def download_file(self, key: str, destination: Path) -> None:
        self.download_calls += 1
        if self.always_outage or self.fail_download_times > 0:
            if self.fail_download_times > 0:
                self.fail_download_times -= 1
            raise EndpointConnectionError(endpoint_url="http://seaweedfs:8333")
        await asyncio.to_thread(destination.parent.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(destination.write_bytes, b"fake-audio-bytes")

    async def head_bucket(self) -> None:
        self.head_calls += 1
        if self.always_outage or self.fail_head_times > 0:
            if self.fail_head_times > 0:
                self.fail_head_times -= 1
            raise EndpointConnectionError(endpoint_url="http://seaweedfs:8333")


class _FakeWorkerPublisher:
    def __init__(self) -> None:
        self.retries: list[tuple[uuid.UUID, int, int]] = []
        self.dlqs: list[tuple[uuid.UUID, int]] = []

    async def publish_retry(self, job_id: uuid.UUID, publish_seq: int, delay_sec: int) -> None:
        self.retries.append((job_id, publish_seq, delay_sec))

    async def publish_dlq(self, job_id: uuid.UUID, publish_seq: int) -> None:
        self.dlqs.append((job_id, publish_seq))


def _make_job(
    *,
    status: str = "queued",
    locked_by: str | None = None,
    lease_expires_at: datetime | None = None,
    retry_count: int = 0,
    lease_recoveries: int = 0,
    republish_count: int = 2,
    publish_seq: int = 1,
    initial_prompt: str | None = None,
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
        file_size_bytes=128,
        s3_input_key=f"raw/2026/12/13/{job_id}/source",
        language="en",
        options_json={
            "vad_filter": True,
            "word_timestamps": False,
            "initial_prompt": initial_prompt,
        },
        webhook_url=webhook_url,
        publish_seq=publish_seq,
        retry_count=retry_count,
        lease_recoveries=lease_recoveries,
        republish_count=republish_count,
        delivery_attempts=0,
        locked_by=locked_by,
        lease_expires_at=lease_expires_at,
        created_at=now,
        updated_at=now,
    )


async def _fake_prepare_audio(
    input_path: Path,
    output_wav_path: Path,
    *,
    settings: Settings,
) -> float:
    await asyncio.to_thread(output_wav_path.write_bytes, b"WAV")
    await asyncio.to_thread(input_path.unlink, missing_ok=True)
    return 4.0


def test_generate_worker_id_is_unique() -> None:
    id1 = generate_worker_id()
    id2 = generate_worker_id()
    assert id1 != id2
    assert len(id1.split(":")) == 3


async def test_processor_completes_job_resets_republish_count_and_enqueues_webhook(
    tmp_path: Path,
) -> None:
    job = _make_job(status="queued", republish_count=3)
    store = _WorkerStore(jobs={job.id: job})
    settings = Settings(asr_engine="mock", lease_duration_sec=30, lease_renew_interval_sec=10)
    engine = MockASREngine(settings)
    engine.load()

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=_FakeWorkerPublisher(),
        engine=engine,
        tmp_base_dir=tmp_path,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    assert acks == 1
    assert job.status == "completed"
    assert job.locked_by is None
    assert job.lease_expires_at is None
    assert job.republish_count == 0
    assert job.delivery_attempts == 1
    assert job.duration_sec == 4.0
    assert job.result_text is not None
    assert len(store.webhooks) == 1
    assert store.webhooks[0].payload_json["event"] == "job.completed"
    assert "text" not in store.webhooks[0].payload_json
    assert not (tmp_path / f"asr_{job.id}").exists()


async def test_processor_duplicate_active_lease_acks_without_running_inference(
    tmp_path: Path,
) -> None:
    future_lease = datetime.now(tz=UTC) + timedelta(seconds=120)
    job = _make_job(
        status="processing", locked_by="other-worker:1:aaaa", lease_expires_at=future_lease
    )
    store = _WorkerStore(jobs={job.id: job})
    settings = Settings(asr_engine="mock")
    engine = MockASREngine(settings)
    engine.load()
    s3 = _FakeWorkerS3()

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=s3,
        rabbitmq_publisher=_FakeWorkerPublisher(),
        engine=engine,
        worker_id="this-worker:2:bbbb",
        tmp_base_dir=tmp_path,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    assert acks == 1
    assert job.status == "processing"
    assert job.locked_by == "other-worker:1:aaaa"
    assert s3.download_calls == 0
    assert store.webhooks == []


async def test_processor_expired_lease_takeover_and_max_recoveries_terminal_fail(
    tmp_path: Path,
) -> None:
    past_lease = datetime.now(tz=UTC) - timedelta(seconds=10)
    recoverable = _make_job(
        status="processing",
        locked_by="dead-worker:1:aaaa",
        lease_expires_at=past_lease,
        lease_recoveries=2,
        republish_count=4,
    )
    exhausted = _make_job(
        status="processing",
        locked_by="dead-worker:2:bbbb",
        lease_expires_at=past_lease,
        lease_recoveries=3,
    )
    store = _WorkerStore(jobs={recoverable.id: recoverable, exhausted.id: exhausted})
    settings = Settings(asr_engine="mock", max_lease_recoveries=3)
    engine = MockASREngine(settings)
    engine.load()

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=_FakeWorkerPublisher(),
        engine=engine,
        tmp_base_dir=tmp_path,
        prepare_audio_fn=_fake_prepare_audio,
    )

    await processor.process_message(
        JobQueueMessage(job_id=recoverable.id, publish_seq=1),
        ack_fn=ack,
    )
    assert recoverable.status == "completed"
    assert recoverable.lease_recoveries == 3
    assert recoverable.republish_count == 0

    await processor.process_message(
        JobQueueMessage(job_id=exhausted.id, publish_seq=1),
        ack_fn=ack,
    )
    assert exhausted.status == "failed"
    assert exhausted.error_code == "max_lease_recoveries_exceeded"
    assert acks == 2
    assert any(
        wh.job_id == exhausted.id and wh.payload_json["event"] == "job.failed"
        for wh in store.webhooks
    )


async def test_processor_discards_result_and_skips_webhook_when_lease_lost_mid_inference(
    tmp_path: Path,
) -> None:
    job = _make_job(status="queued")
    store = _WorkerStore(jobs={job.id: job}, fail_lease_renew=True)
    settings = Settings(asr_engine="mock", lease_duration_sec=10, lease_renew_interval_sec=1)
    object.__setattr__(settings, "lease_renew_interval_sec", 0.05)

    class _SlowEngine:
        is_loaded = True

        def load(self) -> None:
            return None

        def transcribe(
            self,
            wav_path: Path,
            *,
            language: str | None,
            vad_filter: bool,
            word_timestamps: bool,
            initial_prompt: str | None,
        ) -> TranscriptionResult:
            time.sleep(0.2)
            return TranscriptionResult(
                text="stale result",
                segments=[],
                detected_language="en",
                language_probability=0.9,
            )

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=_FakeWorkerPublisher(),
        engine=_SlowEngine(),
        tmp_base_dir=tmp_path,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    assert acks == 1
    assert job.status == "processing"  # Worker never overwrote status after losing lease.
    assert job.result_text is None
    assert store.webhooks == []


async def test_processor_max_processing_sec_hang_triggers_hard_exit(tmp_path: Path) -> None:
    job = _make_job(status="queued")
    store = _WorkerStore(jobs={job.id: job})
    settings = Settings(asr_engine="mock", lease_duration_sec=10, lease_renew_interval_sec=1)
    object.__setattr__(settings, "lease_renew_interval_sec", 0.05)
    object.__setattr__(settings, "max_processing_sec", 0.12)

    exit_codes: list[int] = []

    class _SlowEngine:
        is_loaded = True

        def load(self) -> None:
            return None

        def transcribe(
            self,
            wav_path: Path,
            *,
            language: str | None,
            vad_filter: bool,
            word_timestamps: bool,
            initial_prompt: str | None,
        ) -> TranscriptionResult:
            time.sleep(0.25)
            return TranscriptionResult(
                text="done",
                segments=[],
                detected_language="en",
                language_probability=0.9,
            )

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=_FakeWorkerPublisher(),
        engine=_SlowEngine(),
        tmp_base_dir=tmp_path,
        hard_exit_fn=exit_codes.append,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    assert exit_codes == [1]


async def test_processor_pauses_on_db_and_s3_outage_without_burning_retry_count(
    tmp_path: Path,
) -> None:
    job = _make_job(status="queued", retry_count=0)
    # Fail first DB acquire attempt (outage), then recover on probe.
    store = _WorkerStore(jobs={job.id: job}, fail_db_calls_remaining=1)
    # Fail first S3 download and first S3 health probe, then recover.
    s3 = _FakeWorkerS3(fail_download_times=1, fail_head_times=1)
    rmq = _FakeWorkerPublisher()

    settings = Settings(
        asr_engine="mock",
        dependency_outage_backoff_max_sec=1,
        dependency_outage_exit_sec=10,
    )
    object.__setattr__(settings, "dependency_outage_backoff_max_sec", 0.02)
    engine = MockASREngine(settings)
    engine.load()

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=s3,
        rabbitmq_publisher=rmq,
        engine=engine,
        tmp_base_dir=tmp_path,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    assert acks == 1
    assert job.status == "completed"
    assert job.retry_count == 0
    assert rmq.retries == []
    assert rmq.dlqs == []


async def test_processor_exits_without_ack_when_s3_outage_exceeds_deadline(
    tmp_path: Path,
) -> None:
    job = _make_job(status="queued", retry_count=0)
    store = _WorkerStore(jobs={job.id: job})
    s3 = _FakeWorkerS3(always_outage=True)

    settings = Settings(asr_engine="mock")
    object.__setattr__(settings, "dependency_outage_backoff_max_sec", 0.02)
    object.__setattr__(settings, "dependency_outage_exit_sec", 0.05)
    engine = MockASREngine(settings)
    engine.load()

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=s3,
        rabbitmq_publisher=_FakeWorkerPublisher(),
        engine=engine,
        tmp_base_dir=tmp_path,
        prepare_audio_fn=_fake_prepare_audio,
    )

    with pytest.raises(DependencyOutageExitError):
        await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    # Message MUST remain unacked so closing the channel returns it safely without burning retries.
    assert acks == 0
    assert job.retry_count == 0


async def test_processor_cuda_oom_retries_then_fails_to_dlq_and_exits(tmp_path: Path) -> None:
    # Case 1: retry_count=1 < max_retries=3 -> retry_count becomes 2, delay bucket #2 (30s), exits.
    job_retry = _make_job(
        status="queued",
        retry_count=1,
        publish_seq=2,
        initial_prompt="mock:oom",
    )
    store_1 = _WorkerStore(jobs={job_retry.id: job_retry})
    rmq_1 = _FakeWorkerPublisher()
    exits_1: list[int] = []
    settings_1 = Settings(
        asr_engine="mock",
        max_retries=3,
        retry_delays_sec="10,30,120",
        mock_exit_on_oom=True,
    )
    engine_1 = MockASREngine(settings_1)
    engine_1.load()

    acks_1 = 0

    async def ack_1() -> None:
        nonlocal acks_1
        acks_1 += 1

    processor_1 = WorkerJobProcessor(
        settings=settings_1,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store_1)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=rmq_1,
        engine=engine_1,
        tmp_base_dir=tmp_path,
        hard_exit_fn=exits_1.append,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor_1.process_message(
        JobQueueMessage(job_id=job_retry.id, publish_seq=2),
        ack_fn=ack_1,
    )

    assert acks_1 == 1
    assert job_retry.status == "queued"
    assert job_retry.retry_count == 2
    assert job_retry.publish_seq == 3
    assert rmq_1.retries == [(job_retry.id, 3, 30)]
    assert rmq_1.dlqs == []
    assert exits_1 == [1]

    # Case 2: retry_count=3 >= max_retries=3 -> failed(gpu_oom) + webhook + DLQ (no exit).
    job_terminal = _make_job(
        status="queued",
        retry_count=3,
        publish_seq=4,
        initial_prompt="mock:oom",
    )
    store_2 = _WorkerStore(jobs={job_terminal.id: job_terminal})
    rmq_2 = _FakeWorkerPublisher()
    exits_2: list[int] = []
    settings_2 = Settings(
        asr_engine="mock",
        max_retries=3,
        retry_delays_sec="10,30,120",
        mock_exit_on_oom=False,
    )
    engine_2 = MockASREngine(settings_2)
    engine_2.load()

    acks_2 = 0

    async def ack_2() -> None:
        nonlocal acks_2
        acks_2 += 1

    processor_2 = WorkerJobProcessor(
        settings=settings_2,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store_2)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=rmq_2,
        engine=engine_2,
        tmp_base_dir=tmp_path,
        hard_exit_fn=exits_2.append,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor_2.process_message(
        JobQueueMessage(job_id=job_terminal.id, publish_seq=4),
        ack_fn=ack_2,
    )

    assert acks_2 == 1
    assert job_terminal.status == "failed"
    assert job_terminal.error_code == "gpu_oom"
    assert rmq_2.retries == []
    assert rmq_2.dlqs == [(job_terminal.id, 4)]
    assert len(store_2.webhooks) == 1
    assert store_2.webhooks[0].payload_json["error_code"] == "gpu_oom"
    assert exits_2 == []


async def test_processor_permanent_media_error_marks_failed_without_retry(tmp_path: Path) -> None:
    job = _make_job(status="queued")
    store = _WorkerStore(jobs={job.id: job})
    rmq = _FakeWorkerPublisher()
    settings = Settings(asr_engine="mock")
    engine = MockASREngine(settings)
    engine.load()

    async def failing_prepare(*_args: Any, **_kwargs: Any) -> float:
        raise MediaProcessingError("unsupported_media_format", "Disallowed format: hls")

    acks = 0

    async def ack() -> None:
        nonlocal acks
        acks += 1

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=rmq,
        engine=engine,
        tmp_base_dir=tmp_path,
        prepare_audio_fn=failing_prepare,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)

    assert acks == 1
    assert job.status == "failed"
    assert job.error_code == "unsupported_media_format"
    assert rmq.retries == []
    assert len(store.webhooks) == 1
    assert store.webhooks[0].payload_json["error_code"] == "unsupported_media_format"


async def test_processor_oom_on_faster_whisper_always_exits(tmp_path: Path) -> None:
    job = _make_job(status="queued", retry_count=0, publish_seq=1)
    store = _WorkerStore(jobs={job.id: job})
    rmq = _FakeWorkerPublisher()
    exits: list[int] = []
    settings = Settings(asr_engine="faster_whisper", mock_exit_on_oom=False, retry_delays_sec="10")

    class _OomEngine:
        is_loaded = True

        def load(self) -> None:
            return None

        def transcribe(self, *_args: Any, **_kwargs: Any) -> TranscriptionResult:
            raise CudaOomError("real cuda oom")

    async def ack() -> None:
        return None

    processor = WorkerJobProcessor(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeWorkerS3(),
        rabbitmq_publisher=rmq,
        engine=_OomEngine(),
        tmp_base_dir=tmp_path,
        hard_exit_fn=exits.append,
        prepare_audio_fn=_fake_prepare_audio,
    )
    await processor.process_message(JobQueueMessage(job_id=job.id, publish_seq=1), ack_fn=ack)
    assert exits == [1]
