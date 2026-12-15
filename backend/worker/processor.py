"""Worker job processor: atomic leases, heartbeat hang guard, outage backoff, and error routing."""

from __future__ import annotations

import asyncio
import contextlib
import os
import random
import shutil
import socket
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import Job, WebhookDelivery
from backend.shared.schemas import JobQueueMessage, build_webhook_payload
from backend.worker.engine import (
    ASREngine,
    CudaOomError,
    PermanentInferenceError,
    TransientInferenceError,
)
from backend.worker.media import MediaProcessingError, prepare_audio_wav
from backend.worker.metrics import (
    AUDIO_DURATION_SECONDS,
    DEPENDENCY_OUTAGE_PAUSES_TOTAL,
    INFERENCE_DURATION_SECONDS,
    JOBS_PROCESSED_TOTAL,
    LEASE_LOST_TOTAL,
    OOM_RESTARTS_TOTAL,
    RTF_RATIO,
)

logger = get_logger(__name__)

_TERMINAL_STATUSES = ("completed", "failed")


class WorkerS3Client(Protocol):
    """Minimal S3 client interface required by the worker processor."""

    async def download_file(self, key: str, destination: Path) -> None: ...

    async def head_bucket(self) -> None: ...


class WorkerRabbitPublisher(Protocol):
    """Minimal RabbitMQ publisher interface required for retries and DLQ routing."""

    async def publish_retry(self, job_id: uuid.UUID, publish_seq: int, delay_sec: int) -> None: ...

    async def publish_dlq(self, job_id: uuid.UUID, publish_seq: int) -> None: ...


class DependencyOutageExitError(Exception):
    """Raised when DB or S3 stays unreachable past DEPENDENCY_OUTAGE_EXIT_SEC or shutdown."""


def generate_worker_id() -> str:
    """Generate a unique per-process worker identifier."""
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def is_db_outage_error(exc: BaseException) -> bool:
    """Return True when an exception indicates PostgreSQL connectivity/availability failure."""
    return isinstance(exc, (OperationalError, InterfaceError, DBAPIError, OSError, TimeoutError))


def is_s3_client_5xx_or_network_error(exc: BaseException) -> bool:
    """Return True for S3 network errors or HTTP 5xx server errors."""
    if isinstance(exc, (EndpointConnectionError, BotoCoreError, OSError, TimeoutError)):
        return True
    if isinstance(exc, ClientError):
        status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if isinstance(status_code, int) and status_code >= 500:
            return True
    return False


def is_s3_not_found_error(exc: BaseException) -> bool:
    """Return True when S3 reports 404 / NoSuchKey."""
    if not isinstance(exc, ClientError):
        return False
    code = str(exc.response.get("Error", {}).get("Code", ""))
    status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"404", "NoSuchKey", "NotFound"} or status_code == 404


@dataclass(frozen=True, slots=True)
class AcquiredJob:
    """Snapshot of job fields captured upon lease acquisition."""

    id: uuid.UUID
    s3_input_key: str
    language: str | None
    options_json: dict[str, Any]
    webhook_url: str | None
    retry_count: int
    publish_seq: int


@dataclass(frozen=True, slots=True)
class AcquireResult:
    """Outcome of attempting to acquire a job lease."""

    outcome: Literal[
        "acquired",
        "duplicate_active_lease",
        "terminal_or_missing",
        "max_lease_recoveries_exceeded",
    ]
    job: AcquiredJob | None = None


class WorkerJobProcessor:
    """Executes the full ASR worker job lifecycle with fault-tolerant lease management."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        s3_storage: WorkerS3Client,
        rabbitmq_publisher: WorkerRabbitPublisher,
        engine: ASREngine,
        worker_id: str | None = None,
        shutdown_event: asyncio.Event | None = None,
        tmp_base_dir: Path | None = None,
        hard_exit_fn: Callable[[int], None] | None = None,
        prepare_audio_fn: Callable[..., Awaitable[float]] | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._s3 = s3_storage
        self._rmq = rabbitmq_publisher
        self._engine = engine
        self._worker_id = worker_id or generate_worker_id()
        self._shutdown_event = shutdown_event or asyncio.Event()
        self._tmp_base_dir = tmp_base_dir or Path(tempfile.gettempdir())
        self._hard_exit_fn = hard_exit_fn or os._exit
        self._prepare_audio_fn = prepare_audio_fn or prepare_audio_wav

    @property
    def worker_id(self) -> str:
        return self._worker_id

    async def _probe_db(self) -> bool:
        try:
            async with self._session_factory() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def _probe_s3(self) -> bool:
        try:
            await self._s3.head_bucket()
            return True
        except Exception:
            return False

    async def _wait_for_dependency(
        self,
        *,
        dependency: Literal["postgres", "s3"],
        probe_fn: Callable[[], Awaitable[bool]],
    ) -> None:
        """Pause while holding unacked message until dependency recovers or outage deadline hits."""
        start = time.monotonic()
        attempt = 0

        while True:
            if self._shutdown_event.is_set():
                raise DependencyOutageExitError(
                    f"Shutdown requested during {dependency} outage",
                )

            elapsed = time.monotonic() - start
            if elapsed >= self._settings.dependency_outage_exit_sec:
                logger.error(
                    "dependency_outage_exit_timeout",
                    dependency=dependency,
                    elapsed_sec=round(elapsed, 2),
                    worker_id=self._worker_id,
                )
                raise DependencyOutageExitError(
                    f"{dependency} remained unavailable for {elapsed:.1f}s",
                )

            DEPENDENCY_OUTAGE_PAUSES_TOTAL.labels(dependency=dependency).inc()
            base_delay = min(
                float(2**attempt),
                float(self._settings.dependency_outage_backoff_max_sec),
            )
            # Full jitter in [0.5 * base, 1.0 * base] capped at remaining outage budget.
            jittered = base_delay * (0.5 + 0.5 * random.random())  # noqa: S311
            remaining = max(0.05, self._settings.dependency_outage_exit_sec - elapsed)
            sleep_sec = min(jittered, remaining)
            attempt += 1

            logger.warning(
                "dependency_outage_pause",
                dependency=dependency,
                attempt=attempt,
                sleep_sec=round(sleep_sec, 2),
                worker_id=self._worker_id,
            )

            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=sleep_sec)
                raise DependencyOutageExitError(
                    f"Shutdown requested during {dependency} outage backoff",
                )
            except TimeoutError:
                pass

            if await probe_fn():
                logger.info(
                    "dependency_recovered",
                    dependency=dependency,
                    attempts=attempt,
                    worker_id=self._worker_id,
                )
                return

    async def _run_db_operation(
        self,
        operation: Callable[[], Awaitable[Any]],
    ) -> Any:
        """Execute a DB operation, pausing without burning counters if PostgreSQL is down."""
        while True:
            try:
                return await operation()
            except Exception as exc:
                if not is_db_outage_error(exc):
                    raise
                logger.warning(
                    "postgres_outage_detected",
                    error=str(exc),
                    worker_id=self._worker_id,
                )
                await self._wait_for_dependency(
                    dependency="postgres",
                    probe_fn=self._probe_db,
                )

    def _enqueue_webhook_if_configured(
        self,
        session: AsyncSession,
        *,
        job: Job,
        status: Literal["completed", "failed"],
    ) -> None:
        if not job.webhook_url:
            return
        assert job.finished_at is not None
        payload = build_webhook_payload(
            job_id=job.id,
            status=status,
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

    async def _try_acquire_job(self, job_id: uuid.UUID) -> AcquireResult:
        lease_interval = text("make_interval(secs => :lease_sec)").bindparams(
            lease_sec=self._settings.lease_duration_sec,
        )

        async def _op() -> AcquireResult:
            async with self._session_factory() as session:
                # 1) Standard transition: pending / queued -> processing
                normal_res = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.deleted_at.is_(None),
                        Job.status.in_(("pending", "queued")),
                    )
                    .values(
                        status="processing",
                        locked_by=self._worker_id,
                        lease_expires_at=func.now() + lease_interval,
                        started_at=func.coalesce(Job.started_at, func.now()),
                        republish_count=0,
                        delivery_attempts=Job.delivery_attempts + 1,
                        updated_at=func.now(),
                    )
                    .returning(Job),
                )
                job = normal_res.scalar_one_or_none()
                if job is not None:
                    await session.commit()
                    return AcquireResult(outcome="acquired", job=self._snapshot_job(job))

                # 2) Expired lease takeover: processing (expired) -> processing
                recovery_res = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.deleted_at.is_(None),
                        Job.status == "processing",
                        Job.lease_expires_at < func.now(),
                        Job.lease_recoveries < self._settings.max_lease_recoveries,
                    )
                    .values(
                        locked_by=self._worker_id,
                        lease_expires_at=func.now() + lease_interval,
                        lease_recoveries=Job.lease_recoveries + 1,
                        republish_count=0,
                        delivery_attempts=Job.delivery_attempts + 1,
                        updated_at=func.now(),
                    )
                    .returning(Job),
                )
                recovered = recovery_res.scalar_one_or_none()
                if recovered is not None:
                    await session.commit()
                    return AcquireResult(outcome="acquired", job=self._snapshot_job(recovered))

                # 3) Inspect current row to distinguish active lease vs terminal vs max recoveries
                inspect_res = await session.execute(
                    select(Job).where(Job.id == job_id),
                )
                existing = inspect_res.scalar_one_or_none()
                if (
                    existing is None
                    or existing.deleted_at is not None
                    or existing.status in _TERMINAL_STATUSES
                ):
                    return AcquireResult(outcome="terminal_or_missing")

                if existing.status == "processing":
                    expired_check = await session.execute(
                        select(Job.id).where(
                            Job.id == job_id,
                            Job.deleted_at.is_(None),
                            Job.status == "processing",
                            Job.lease_expires_at < func.now(),
                            Job.lease_recoveries >= self._settings.max_lease_recoveries,
                        ),
                    )
                    if expired_check.scalar_one_or_none() is not None:
                        fail_res = await session.execute(
                            update(Job)
                            .where(
                                Job.id == job_id,
                                Job.deleted_at.is_(None),
                                Job.status == "processing",
                                Job.lease_expires_at < func.now(),
                                Job.lease_recoveries >= self._settings.max_lease_recoveries,
                            )
                            .values(
                                status="failed",
                                locked_by=None,
                                lease_expires_at=None,
                                error_code="max_lease_recoveries_exceeded",
                                error_message="Job exceeded maximum lease recovery attempts",
                                finished_at=func.now(),
                                updated_at=func.now(),
                            )
                            .returning(Job),
                        )
                        failed_job = fail_res.scalar_one_or_none()
                        if failed_job is not None:
                            self._enqueue_webhook_if_configured(
                                session,
                                job=failed_job,
                                status="failed",
                            )
                            await session.commit()
                            JOBS_PROCESSED_TOTAL.labels(
                                status="failed",
                                error_code="max_lease_recoveries_exceeded",
                            ).inc()
                            return AcquireResult(outcome="max_lease_recoveries_exceeded")

                    return AcquireResult(outcome="duplicate_active_lease")

                return AcquireResult(outcome="terminal_or_missing")

        result: AcquireResult = await self._run_db_operation(_op)
        return result

    @staticmethod
    def _snapshot_job(job: Job) -> AcquiredJob:
        return AcquiredJob(
            id=job.id,
            s3_input_key=job.s3_input_key,
            language=job.language,
            options_json=dict(job.options_json or {}),
            webhook_url=job.webhook_url,
            retry_count=int(job.retry_count),
            publish_seq=int(job.publish_seq),
        )

    async def _renew_lease_once(self, job_id: uuid.UUID) -> bool:
        lease_interval = text("make_interval(secs => :lease_sec)").bindparams(
            lease_sec=self._settings.lease_duration_sec,
        )
        async with self._session_factory() as session:
            result = await session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status == "processing",
                    Job.locked_by == self._worker_id,
                )
                .values(
                    lease_expires_at=func.now() + lease_interval,
                    updated_at=func.now(),
                )
                .returning(Job.id),
            )
            renewed_id = result.scalar_one_or_none()
            await session.commit()
            return renewed_id is not None

    async def _lease_heartbeat_loop(
        self,
        *,
        job_id: uuid.UUID,
        lease_lost: asyncio.Event,
        stop_event: asyncio.Event,
        started_monotonic: float,
    ) -> None:
        """Periodically renew DB lease and enforce hard MAX_PROCESSING_SEC hang protection."""
        while not stop_event.is_set():
            elapsed = time.monotonic() - started_monotonic
            remaining_before_hang = self._settings.max_processing_sec - elapsed
            if remaining_before_hang <= 0:
                logger.error(
                    "processing_timeout_hang",
                    job_id=str(job_id),
                    worker_id=self._worker_id,
                    elapsed_sec=round(elapsed, 2),
                    max_processing_sec=self._settings.max_processing_sec,
                )
                self._hard_exit_fn(1)
                return

            wait_sec = min(float(self._settings.lease_renew_interval_sec), remaining_before_hang)
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=wait_sec)
                return
            except TimeoutError:
                pass

            elapsed_after_wait = time.monotonic() - started_monotonic
            if elapsed_after_wait >= self._settings.max_processing_sec:
                logger.error(
                    "processing_timeout_hang",
                    job_id=str(job_id),
                    worker_id=self._worker_id,
                    elapsed_sec=round(elapsed_after_wait, 2),
                    max_processing_sec=self._settings.max_processing_sec,
                )
                self._hard_exit_fn(1)
                return

            try:
                renewed = await self._renew_lease_once(job_id)
            except Exception as exc:
                logger.warning(
                    "lease_heartbeat_error",
                    job_id=str(job_id),
                    worker_id=self._worker_id,
                    error=str(exc),
                )
                continue

            if not renewed:
                LEASE_LOST_TOTAL.inc()
                lease_lost.set()
                logger.warning(
                    "lease_lost",
                    job_id=str(job_id),
                    worker_id=self._worker_id,
                )
                return

    async def _download_with_outage_handling(
        self,
        *,
        job: AcquiredJob,
        destination: Path,
    ) -> None:
        """Download source object from S3, distinguishing global S3 outage vs transient/missing."""
        while True:
            try:
                await self._s3.download_file(job.s3_input_key, destination)
                return
            except Exception as exc:
                if is_s3_not_found_error(exc):
                    raise MediaProcessingError(
                        "media_not_found",
                        f"Source media object not found in S3: {job.s3_input_key}",
                    ) from exc

                if is_s3_client_5xx_or_network_error(exc):
                    # Verify whether S3 is globally down vs a single transient 5xx on a healthy S3.
                    s3_healthy = await self._probe_s3()
                    if not s3_healthy:
                        logger.warning(
                            "s3_outage_detected",
                            job_id=str(job.id),
                            error=str(exc),
                            worker_id=self._worker_id,
                        )
                        await self._wait_for_dependency(
                            dependency="s3",
                            probe_fn=self._probe_s3,
                        )
                        continue
                    raise TransientInferenceError(f"Transient S3 error: {exc}") from exc

                raise MediaProcessingError(
                    "s3_download_failed",
                    f"S3 download failed: {exc}",
                ) from exc

    async def _mark_completed(
        self,
        *,
        job_id: uuid.UUID,
        duration_sec: float,
        processing_time_sec: float,
        detected_language: str | None,
        language_probability: float | None,
        result_text: str,
        result_segments: list[dict[str, Any]],
    ) -> bool:
        async def _op() -> bool:
            async with self._session_factory() as session:
                res = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.status == "processing",
                        Job.locked_by == self._worker_id,
                    )
                    .values(
                        status="completed",
                        locked_by=None,
                        lease_expires_at=None,
                        detected_language=detected_language,
                        language_probability=language_probability,
                        duration_sec=duration_sec,
                        processing_time_sec=processing_time_sec,
                        result_text=result_text,
                        result_segments=result_segments,
                        error_code=None,
                        error_message=None,
                        finished_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(Job),
                )
                completed_job = res.scalar_one_or_none()
                if completed_job is None:
                    await session.rollback()
                    return False
                self._enqueue_webhook_if_configured(
                    session,
                    job=completed_job,
                    status="completed",
                )
                await session.commit()
                return True

        updated: bool = await self._run_db_operation(_op)
        return updated

    async def _mark_failed(
        self,
        *,
        job_id: uuid.UUID,
        error_code: str,
        error_message: str,
    ) -> int | None:
        """Mark owned processing job as failed + outbox webhook; returns publish_seq if updated."""

        async def _op() -> int | None:
            async with self._session_factory() as session:
                res = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.status == "processing",
                        Job.locked_by == self._worker_id,
                    )
                    .values(
                        status="failed",
                        locked_by=None,
                        lease_expires_at=None,
                        error_code=error_code,
                        error_message=error_message[:2000],
                        finished_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(Job),
                )
                failed_job = res.scalar_one_or_none()
                if failed_job is None:
                    await session.rollback()
                    return None
                self._enqueue_webhook_if_configured(
                    session,
                    job=failed_job,
                    status="failed",
                )
                await session.commit()
                return int(failed_job.publish_seq)

        seq: int | None = await self._run_db_operation(_op)
        return seq

    async def _transition_to_retry_queued(self, job_id: uuid.UUID) -> tuple[int, int] | None:
        """Transition owned processing job to queued (retry_count+1, publish_seq+1)."""

        async def _op() -> tuple[int, int] | None:
            async with self._session_factory() as session:
                res = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.status == "processing",
                        Job.locked_by == self._worker_id,
                    )
                    .values(
                        status="queued",
                        locked_by=None,
                        lease_expires_at=None,
                        retry_count=Job.retry_count + 1,
                        publish_seq=Job.publish_seq + 1,
                        last_published_at=func.now(),
                        updated_at=func.now(),
                    )
                    .returning(Job.publish_seq, Job.retry_count),
                )
                row = res.one_or_none()
                if row is None:
                    await session.rollback()
                    return None
                await session.commit()
                return int(row[0]), int(row[1])

        result: tuple[int, int] | None = await self._run_db_operation(_op)
        return result

    async def _handle_retryable_failure(
        self,
        *,
        job: AcquiredJob,
        error_code: str,
        error_message: str,
        ack_fn: Callable[[], Awaitable[None]],
        is_oom: bool,
    ) -> None:
        if job.retry_count < self._settings.max_retries:
            retry_transition = await self._transition_to_retry_queued(job.id)
            if retry_transition is not None:
                new_publish_seq, new_retry_count = retry_transition
                delay_sec = self._settings.retry_delay_for_attempt(new_retry_count)
                try:
                    await self._rmq.publish_retry(job.id, new_publish_seq, delay_sec)
                except Exception as pub_exc:
                    # Already committed as 'queued'; Sweeper recovers after QUEUED_STALE_SEC.
                    logger.warning(
                        "retry_publish_failed_sweeper_will_recover",
                        job_id=str(job.id),
                        publish_seq=new_publish_seq,
                        delay_sec=delay_sec,
                        error=str(pub_exc),
                    )
                JOBS_PROCESSED_TOTAL.labels(status="retried", error_code=error_code).inc()
            await ack_fn()
        else:
            final_seq = await self._mark_failed(
                job_id=job.id,
                error_code=error_code,
                error_message=error_message,
            )
            if final_seq is not None:
                try:
                    await self._rmq.publish_dlq(job.id, final_seq)
                except Exception as dlq_exc:
                    logger.warning(
                        "dlq_publish_failed_after_terminal_fail",
                        job_id=str(job.id),
                        error=str(dlq_exc),
                    )
                JOBS_PROCESSED_TOTAL.labels(status="failed", error_code=error_code).inc()
            await ack_fn()

        if is_oom:
            OOM_RESTARTS_TOTAL.inc()
            should_exit = self._settings.asr_engine != "mock" or self._settings.mock_exit_on_oom
            if should_exit:
                logger.error(
                    "cuda_oom_exiting_process",
                    job_id=str(job.id),
                    worker_id=self._worker_id,
                )
                self._hard_exit_fn(1)

    async def process_message(
        self,
        message: JobQueueMessage,
        *,
        ack_fn: Callable[[], Awaitable[None]],
    ) -> None:
        """Process a single RabbitMQ job message under manual ACK discipline."""
        job_id = message.job_id
        acquire = await self._try_acquire_job(job_id)

        if acquire.outcome == "duplicate_active_lease":
            logger.info(
                "duplicate_active_lease",
                job_id=str(job_id),
                publish_seq=message.publish_seq,
                worker_id=self._worker_id,
            )
            await ack_fn()
            return

        if acquire.outcome in {"terminal_or_missing", "max_lease_recoveries_exceeded"}:
            logger.info(
                "job_skipped_on_acquire",
                job_id=str(job_id),
                outcome=acquire.outcome,
                worker_id=self._worker_id,
            )
            await ack_fn()
            return

        assert acquire.job is not None
        job = acquire.job

        work_dir = self._tmp_base_dir / f"asr_{job.id}"
        source_path = work_dir / "source"
        wav_path = work_dir / "audio.wav"

        lease_lost = asyncio.Event()
        stop_heartbeat = asyncio.Event()
        started_monotonic = time.monotonic()
        heartbeat_task = asyncio.create_task(
            self._lease_heartbeat_loop(
                job_id=job.id,
                lease_lost=lease_lost,
                stop_event=stop_heartbeat,
                started_monotonic=started_monotonic,
            ),
        )

        try:
            work_dir.mkdir(parents=True, exist_ok=True)
            await self._download_with_outage_handling(job=job, destination=source_path)

            if lease_lost.is_set():
                logger.warning("lease_lost_before_transcode", job_id=str(job.id))
                await ack_fn()
                return

            audio_duration_sec = await self._prepare_audio_fn(
                source_path,
                wav_path,
                settings=self._settings,
            )

            if lease_lost.is_set():
                logger.warning("lease_lost_before_inference", job_id=str(job.id))
                await ack_fn()
                return

            vad_filter = bool(job.options_json.get("vad_filter", True))
            word_timestamps = bool(job.options_json.get("word_timestamps", False))
            raw_prompt = job.options_json.get("initial_prompt")
            initial_prompt = str(raw_prompt) if raw_prompt is not None else None

            infer_start = time.monotonic()
            transcription = await asyncio.to_thread(
                self._engine.transcribe,
                wav_path,
                language=job.language,
                vad_filter=vad_filter,
                word_timestamps=word_timestamps,
                initial_prompt=initial_prompt,
            )
            infer_duration_sec = time.monotonic() - infer_start

            if lease_lost.is_set():
                logger.warning("lease_lost_during_inference_discarding_result", job_id=str(job.id))
                await ack_fn()
                return

            saved = await self._mark_completed(
                job_id=job.id,
                duration_sec=audio_duration_sec,
                processing_time_sec=infer_duration_sec,
                detected_language=transcription.detected_language,
                language_probability=transcription.language_probability,
                result_text=transcription.text,
                result_segments=transcription.segments,
            )
            if saved:
                INFERENCE_DURATION_SECONDS.observe(infer_duration_sec)
                AUDIO_DURATION_SECONDS.observe(audio_duration_sec)
                if audio_duration_sec > 0:
                    RTF_RATIO.observe(infer_duration_sec / audio_duration_sec)
                JOBS_PROCESSED_TOTAL.labels(status="completed", error_code="none").inc()
            else:
                logger.warning("lease_lost_on_final_commit", job_id=str(job.id))

            await ack_fn()

        except CudaOomError as exc:
            await self._handle_retryable_failure(
                job=job,
                error_code="gpu_oom",
                error_message=str(exc),
                ack_fn=ack_fn,
                is_oom=True,
            )
        except TransientInferenceError as exc:
            await self._handle_retryable_failure(
                job=job,
                error_code="transient_error",
                error_message=str(exc),
                ack_fn=ack_fn,
                is_oom=False,
            )
        except (MediaProcessingError, PermanentInferenceError) as exc:
            marked = await self._mark_failed(
                job_id=job.id,
                error_code=exc.error_code,
                error_message=exc.error_message,
            )
            if marked is not None:
                JOBS_PROCESSED_TOTAL.labels(status="failed", error_code=exc.error_code).inc()
            await ack_fn()
        except DependencyOutageExitError:
            # Do NOT ack: closing connection returns the message cleanly to the queue.
            raise
        except Exception as exc:
            logger.exception(
                "worker_unexpected_error",
                job_id=str(job.id),
                worker_id=self._worker_id,
            )
            marked = await self._mark_failed(
                job_id=job.id,
                error_code="internal_worker_error",
                error_message=str(exc),
            )
            if marked is not None:
                JOBS_PROCESSED_TOTAL.labels(
                    status="failed",
                    error_code="internal_worker_error",
                ).inc()
            await ack_fn()
        finally:
            stop_heartbeat.set()
            heartbeat_task.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
            except asyncio.CancelledError:
                pass
            shutil.rmtree(work_dir, ignore_errors=True)