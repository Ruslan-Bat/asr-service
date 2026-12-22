"""Unit tests for /v1/transcriptions* endpoints, idempotency, export, and PII soft-delete."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import httpx
from fastapi import FastAPI
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import AuthenticatedPrincipal
from backend.api.backpressure import BackpressureController
from backend.api.dependencies import (
    get_app_settings,
    get_backpressure_controller,
    get_db_session,
    get_rabbitmq_client,
    get_rate_limiter,
    get_s3_storage,
    require_authenticated_user,
)
from backend.api.routes.transcriptions import router as transcriptions_router
from backend.shared.config import Settings
from backend.shared.models import Job, WebhookDelivery
from backend.shared.rabbitmq import ASR_JOBS_QUEUE
from backend.shared.schemas import compute_request_fingerprint


@dataclass
class _InMemoryStore:
    jobs: dict[uuid.UUID, Job] = field(default_factory=dict)
    webhooks: dict[uuid.UUID, WebhookDelivery] = field(default_factory=dict)
    raise_integrity_error_once: bool = False


class _FakeQueryResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeQueryResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one(self) -> Any:
        assert len(self._rows) == 1
        return self._rows[0]

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _InMemoryTranscriptionSession:
    def __init__(self, store: _InMemoryStore) -> None:
        self._store = store
        self._pending_jobs: list[Job] = []

    def add(self, obj: Any) -> None:
        if isinstance(obj, Job):
            self._pending_jobs.append(obj)

    async def rollback(self) -> None:
        self._pending_jobs.clear()

    async def commit(self) -> None:
        if self._pending_jobs and self._store.raise_integrity_error_once:
            self._store.raise_integrity_error_once = False
            raise IntegrityError(
                "INSERT INTO jobs",
                {},
                Exception(
                    "duplicate key value violates unique constraint uq_jobs_user_idempotency"
                ),
            )

        now = datetime.now(tz=UTC)
        for job in self._pending_jobs:
            if job.created_at is None:
                job.created_at = now
            if job.updated_at is None:
                job.updated_at = now
            self._store.jobs[job.id] = job
        self._pending_jobs.clear()

    async def refresh(self, obj: Any) -> None:
        now = datetime.now(tz=UTC)
        if isinstance(obj, Job):
            if obj.created_at is None:
                obj.created_at = now
            if obj.updated_at is None:
                obj.updated_at = now

    async def execute(self, statement: Any) -> _FakeQueryResult:
        compiled = statement.compile(dialect=postgresql.dialect()) # type: ignore[no-untyped-call]
        sql_upper = str(compiled).lstrip().upper()
        params = dict(compiled.params)
        now = datetime.now(tz=UTC)

        if sql_upper.startswith("UPDATE WEBHOOK_DELIVERIES"):
            job_id = params.get("job_id_1")
            for wh in self._store.webhooks.values():
                if wh.job_id == job_id and wh.status == "pending":
                    wh.status = "failed"
                    wh.url = "[deleted]"
                    wh.payload_json = {}
                    wh.last_error = "job_deleted"
                    wh.updated_at = now
            return _FakeQueryResult([])

        if sql_upper.startswith("UPDATE JOBS"):
            job_id = params.get("id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            if job is None:
                return _FakeQueryResult([])

            # Soft-delete + PII scrub transition
            if params.get("original_filename") == "[deleted]":
                user_id = params.get("user_id_1")
                if (
                    job.user_id != user_id
                    or job.deleted_at is not None
                    or job.status == "processing"
                ):
                    return _FakeQueryResult([])
                job.result_text = None
                job.result_segments = None
                job.original_filename = "[deleted]"
                job.webhook_url = None
                job.deleted_at = now
                job.updated_at = now
                return _FakeQueryResult([job.id])

            # pending -> queued transition after RabbitMQ publish
            if params.get("status") == "queued":
                if job.status == "pending" and job.deleted_at is None:
                    job.status = "queued"
                    job.last_published_at = now
                    job.updated_at = now
                    return _FakeQueryResult([job.id])
                return _FakeQueryResult([])

            # Best-effort S3 deletion marker
            if "MEDIA_DELETED_AT" in sql_upper:
                if job.media_deleted_at is None:
                    job.media_deleted_at = now
                    job.updated_at = now
                return _FakeQueryResult([])

            return _FakeQueryResult([])

        # Backpressure SUM(file_size_bytes) query
        if "SUM(JOBS.FILE_SIZE_BYTES)" in sql_upper:
            total_bytes = sum(
                job.file_size_bytes
                for job in self._store.jobs.values()
                if job.deleted_at is None and job.status in {"pending", "queued", "processing"}
            )
            return _FakeQueryResult([total_bytes])

        # SELECT COUNT(jobs.id)
        if "COUNT(JOBS.ID)" in sql_upper:
            user_id = params.get("user_id_1")
            status_filter = params.get("status_1")
            matching = [
                job
                for job in self._store.jobs.values()
                if job.deleted_at is None
                and (user_id is None or job.user_id == user_id)
                and (status_filter is None or job.status == status_filter)
            ]
            return _FakeQueryResult([len(matching)])

        # SELECT jobs.status, jobs.deleted_at (conflict re-check on DELETE)
        if sql_upper.startswith("SELECT JOBS.STATUS, JOBS.DELETED_AT"):
            job_id = params.get("id_1")
            user_id = params.get("user_id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            if job is not None and job.user_id == user_id:
                return _FakeQueryResult([(job.status, job.deleted_at)])
            return _FakeQueryResult([])

        # SELECT jobs.status (status reload after conditional UPDATE)
        if sql_upper.startswith("SELECT JOBS.STATUS FROM JOBS"):
            job_id = params.get("id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            return _FakeQueryResult([job.status] if job is not None else [])

        # General SELECT Job
        job_id = params.get("id_1")
        user_id = params.get("user_id_1")
        idempotency_key = params.get("idempotency_key_1")
        status_filter = params.get("status_1")

        matches = [
            job
            for job in self._store.jobs.values()
            if job.deleted_at is None
            and (job_id is None or job.id == job_id)
            and (user_id is None or job.user_id == user_id)
            and (idempotency_key is None or job.idempotency_key == idempotency_key)
            and (status_filter is None or job.status == status_filter)
        ]
        matches.sort(key=lambda item: item.created_at, reverse=True)

        limit_clause = getattr(statement, "_limit_clause", None)
        offset_clause = getattr(statement, "_offset_clause", None)
        offset_val = int(getattr(offset_clause, "value", 0) or 0)
        limit_val = getattr(limit_clause, "value", None)
        if offset_val:
            matches = matches[offset_val:]
        if limit_val is not None:
            matches = matches[: int(limit_val)]

        return _FakeQueryResult(matches)


class _FakeS3Storage:
    def __init__(self, *, fail_delete: bool = False) -> None:
        self.fail_delete = fail_delete
        self.uploaded_objects: dict[str, bytes] = {}
        self.deleted_keys: list[str] = []
        self.presigned_requests: list[str] = []
        self._inflight_parts: dict[str, list[bytes]] = {}

    async def create_multipart_upload(self, key: str, content_type: str) -> str:
        upload_id = f"up-{uuid.uuid4().hex[:8]}"
        self._inflight_parts[upload_id] = []
        return upload_id

    async def upload_part(
        self,
        *,
        key: str,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> str:
        self._inflight_parts[upload_id].append(body)
        return f'"etag-{part_number}"'

    async def complete_multipart_upload(
        self,
        *,
        key: str,
        upload_id: str,
        parts: list[dict[str, object]],
    ) -> None:
        self.uploaded_objects[key] = b"".join(self._inflight_parts.pop(upload_id, []))

    async def abort_multipart_upload(self, *, key: str, upload_id: str) -> None:
        self._inflight_parts.pop(upload_id, None)

    async def delete_object(self, key: str) -> None:
        if self.fail_delete:
            raise RuntimeError("S3 unavailable")
        self.deleted_keys.append(key)
        self.uploaded_objects.pop(key, None)

    async def generate_presigned_get_url(self, key: str, ttl_sec: int | None = None) -> str:
        self.presigned_requests.append(key)
        return f"http://localhost:8333/asr-media/{key}?X-Amz-Signature=test"


class _FakeRabbitMQClient:
    def __init__(self, *, fail_publish: bool = False) -> None:
        self.fail_publish = fail_publish
        self.published: list[tuple[uuid.UUID, int]] = []

    async def publish_job(self, job_id: uuid.UUID, publish_seq: int) -> None:
        if self.fail_publish:
            raise ConnectionError("RabbitMQ broker unavailable")
        self.published.append((job_id, publish_seq))

    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int:
        return 0


class _AllowAllRateLimiter:
    async def check_and_consume(self, session: AsyncSession, key: str) -> None:
        return None


def _build_multipart_payload(
    *,
    boundary: str = "asrtestboundary",
    file_bytes: bytes = b"RIFF....WAVEfmt ",
    filename: str = "sample.wav",
    content_type: str = "audio/wav",
    fields: dict[str, str] | None = None,
) -> tuple[bytes, dict[str, str]]:
    chunks: list[bytes] = [
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode(),
        file_bytes,
        b"\r\n",
    ]
    for name, value in (fields or {}).items():
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n"
            ).encode(),
        )
    chunks.append(f"--{boundary}--\r\n".encode())
    body = b"".join(chunks)
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    return body, headers


def _build_app(
    *,
    store: _InMemoryStore,
    s3: _FakeS3Storage,
    rmq: _FakeRabbitMQClient,
    user_id: str = "alice",
    settings: Settings | None = None,
) -> FastAPI:
    resolved_settings = settings or Settings(backpressure_cache_ttl_sec=0.0)
    bp = BackpressureController(resolved_settings, rmq)
    limiter = _AllowAllRateLimiter()

    app = FastAPI()
    app.include_router(transcriptions_router)

    async def _override_session() -> AsyncIterator[_InMemoryTranscriptionSession]:
        yield _InMemoryTranscriptionSession(store)

    async def _override_user() -> AuthenticatedPrincipal:
        return AuthenticatedPrincipal(user_id=user_id, auth_type="jwt", api_key_id=None)

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[require_authenticated_user] = _override_user
    app.dependency_overrides[get_app_settings] = lambda: resolved_settings
    app.dependency_overrides[get_s3_storage] = lambda: s3
    app.dependency_overrides[get_rabbitmq_client] = lambda: rmq
    app.dependency_overrides[get_backpressure_controller] = lambda: bp
    app.dependency_overrides[get_rate_limiter] = lambda: limiter
    return app

class _UnsetType:
    pass


_UNSET = _UnsetType()

def _make_job(
    *,
    user_id: str = "alice",
    status: str = "completed",
    original_filename: str = "interview.wav",
    file_size_bytes: int = 1024,
    idempotency_key: str | None = None,
    content_length_hint: int | None = None,
    request_fingerprint: str | None = None,
    created_at: datetime | None = None,
    media_deleted_at: datetime | None = None,
    transcript_purged_at: datetime | None = None,
    result_text: str | _UnsetType | None = _UNSET,
    result_segments: list[dict[str, Any]] | _UnsetType | None = _UNSET,
) -> Job:
    now = created_at or datetime.now(tz=UTC)
    job_id = uuid.uuid4()

    if isinstance(result_text, _UnsetType):
        resolved_text: str | None = (
            None if transcript_purged_at is not None else "Hello transcript"
        )
    else:
        resolved_text = result_text

    if isinstance(result_segments, _UnsetType):
        resolved_segments: list[dict[str, Any]] | None = (
            None
            if transcript_purged_at is not None
            else [{"id": 0, "start": 0.0, "end": 2.0, "text": "Hello transcript"}]
        )
    else:
        resolved_segments = result_segments
    return Job(
        id=job_id,
        user_id=user_id,
        api_key_id=None,
        idempotency_key=idempotency_key,
        request_fingerprint=request_fingerprint,
        content_length_hint=content_length_hint,
        status=status,
        original_filename=original_filename,
        content_type="audio/wav",
        file_size_bytes=file_size_bytes,
        s3_input_key=f"raw/2026/12/13/{job_id}/source",
        media_deleted_at=media_deleted_at,
        deleted_at=None,
        transcript_purged_at=transcript_purged_at,
        language="en",
        options_json={"vad_filter": True, "word_timestamps": False, "initial_prompt": None},
        webhook_url="https://hooks.example.com/asr",
        detected_language="en",
        language_probability=0.98,
        duration_sec=12.5,
        processing_time_sec=1.2,
        result_text=resolved_text,
        result_segments=resolved_segments,
        error_code=None,
        error_message=None,
        publish_seq=1,
        retry_count=0,
        lease_recoveries=0,
        republish_count=0,
        delivery_attempts=0,
        created_at=now,
        started_at=now,
        finished_at=now if status in {"completed", "failed"} else None,
        updated_at=now,
    )


async def test_create_transcription_streams_to_s3_and_enqueues_202() -> None:
    store = _InMemoryStore()
    s3 = _FakeS3Storage()
    rmq = _FakeRabbitMQClient()
    app = _build_app(store=store, s3=s3, rmq=rmq)

    body, headers = _build_multipart_payload(
        file_bytes=b"abc123456789",
        filename="voice.mp3",
        content_type="audio/mpeg",
        fields={"language": "en", "word_timestamps": "true"},
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.post("/v1/transcriptions", content=body, headers=headers)

    assert resp.status_code == 202
    data = resp.json()
    job_id = uuid.UUID(data["job_id"])
    assert data["status"] == "queued"
    assert len(s3.uploaded_objects) == 1
    assert rmq.published == [(job_id, 1)]
    stored = store.jobs[job_id]
    assert stored.status == "queued"
    assert stored.file_size_bytes == 12
    assert stored.original_filename == "voice.mp3"
    assert stored.options_json["word_timestamps"] is True


async def test_create_transcription_rabbitmq_down_returns_202_pending() -> None:
    store = _InMemoryStore()
    s3 = _FakeS3Storage()
    rmq = _FakeRabbitMQClient(fail_publish=True)
    app = _build_app(store=store, s3=s3, rmq=rmq)

    body, headers = _build_multipart_payload(file_bytes=b"audio-bytes")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.post("/v1/transcriptions", content=body, headers=headers)

    assert resp.status_code == 202
    data = resp.json()
    assert data["status"] == "pending"
    assert store.jobs[uuid.UUID(data["job_id"])].status == "pending"
    assert rmq.published == []


async def test_create_transcription_idempotency_precheck_replay_200_and_size_mismatch_409() -> None:
    store = _InMemoryStore()
    s3 = _FakeS3Storage()
    rmq = _FakeRabbitMQClient()

    body, headers = _build_multipart_payload(file_bytes=b"identical-audio")
    existing = _make_job(
        user_id="alice",
        status="queued",
        idempotency_key="idem-key-1",
        content_length_hint=len(body),
    )
    store.jobs[existing.id] = existing

    app = _build_app(store=store, s3=s3, rmq=rmq)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        replay = await client.post(
            "/v1/transcriptions",
            content=body,
            headers={**headers, "Idempotency-Key": "idem-key-1"},
        )
        assert replay.status_code == 200
        assert replay.json()["job_id"] == str(existing.id)
        # Pre-check must avoid S3 upload and RabbitMQ publish.
        assert s3.uploaded_objects == {}
        assert rmq.published == []

        different_body, different_headers = _build_multipart_payload(
            file_bytes=b"much-larger-audio-payload",
        )
        conflict = await client.post(
            "/v1/transcriptions",
            content=different_body,
            headers={**different_headers, "Idempotency-Key": "idem-key-1"},
        )
        assert conflict.status_code == 409
        assert s3.uploaded_objects == {}


async def test_create_transcription_idempotency_race_integrity_error_deletes_s3_duplicate() -> None:
    fingerprint = compute_request_fingerprint(
        language="en",
        vad_filter=True,
        word_timestamps=False,
        initial_prompt=None,
        webhook_url=None,
    )
    existing = _make_job(
        user_id="alice",
        status="queued",
        original_filename="clip.wav",
        file_size_bytes=10,
        idempotency_key="race-key",
        request_fingerprint=fingerprint,
    )

    # Case 1: concurrent identical request -> IntegrityError -> delete duplicate S3 -> 200 OK.
    store = _InMemoryStore(raise_integrity_error_once=True)
    s3 = _FakeS3Storage()
    rmq = _FakeRabbitMQClient()

    class _RaceSession(_InMemoryTranscriptionSession):
        def __init__(self, st: _InMemoryStore) -> None:
            super().__init__(st)
            self._precheck_done = False

        async def execute(self, statement: Any) -> _FakeQueryResult:
            # First pre-check sees nothing (simulating concurrent race); after IntegrityError
            # the winner's row is present in the store.
            compiled = statement.compile(dialect=postgresql.dialect()) # type: ignore[no-untyped-call]
            if "idempotency_key_1" in compiled.params and not self._precheck_done:
                self._precheck_done = True
                return _FakeQueryResult([])
            return await super().execute(statement)

        async def commit(self) -> None:
            if self._pending_jobs and self._store.raise_integrity_error_once:
                self._store.jobs[existing.id] = existing
            await super().commit()

    app = _build_app(store=store, s3=s3, rmq=rmq)

    async def _override_race_session() -> AsyncIterator[_RaceSession]:
        yield _RaceSession(store)

    app.dependency_overrides[get_db_session] = _override_race_session

    body, headers = _build_multipart_payload(
        file_bytes=b"0123456789",
        filename="clip.wav",
        fields={"language": "en"},
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp_ok = await client.post(
            "/v1/transcriptions",
            content=body,
            headers={**headers, "Idempotency-Key": "race-key"},
        )
        assert resp_ok.status_code == 200
        assert resp_ok.json()["job_id"] == str(existing.id)
        assert len(s3.deleted_keys) == 1
        assert s3.uploaded_objects == {}

    # Case 2: concurrent request with different options/size -> delete duplicate S3 -> 409 Conflict.
    store_conflict = _InMemoryStore(raise_integrity_error_once=True)
    s3_conflict = _FakeS3Storage()
    app_conflict = _build_app(store=store_conflict, s3=s3_conflict, rmq=rmq)

    async def _override_conflict_session() -> AsyncIterator[_RaceSession]:
        yield _RaceSession(store_conflict)

    app_conflict.dependency_overrides[get_db_session] = _override_conflict_session
    diff_body, diff_headers = _build_multipart_payload(
        file_bytes=b"0123456789",
        filename="other_name.wav",
        fields={"language": "en"},
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_conflict),
        base_url="http://test",
    ) as client:
        resp_conflict = await client.post(
            "/v1/transcriptions",
            content=diff_body,
            headers={**diff_headers, "Idempotency-Key": "race-key"},
        )
        assert resp_conflict.status_code == 409
        assert len(s3_conflict.deleted_keys) == 1


async def test_create_transcription_rejects_blank_or_overlong_idempotency_key() -> None:
    app = _build_app(store=_InMemoryStore(), s3=_FakeS3Storage(), rmq=_FakeRabbitMQClient())
    body, headers = _build_multipart_payload()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        blank_resp = await client.post(
            "/v1/transcriptions",
            content=body,
            headers={**headers, "Idempotency-Key": "   "},
        )
        assert blank_resp.status_code == 422

        long_resp = await client.post(
            "/v1/transcriptions",
            content=body,
            headers={**headers, "Idempotency-Key": "k" * 129},
        )
        assert long_resp.status_code == 422


async def test_list_and_get_transcriptions_pagination_filter_isolation_media_and_purged() -> None:
    now = datetime.now(tz=UTC)
    j1 = _make_job(user_id="alice", status="completed", created_at=now - timedelta(minutes=3))
    j2 = _make_job(
        user_id="alice",
        status="queued",
        created_at=now - timedelta(minutes=2),
        media_deleted_at=now,
    )
    j_purged = _make_job(
        user_id="alice",
        status="completed",
        created_at=now - timedelta(minutes=1),
        transcript_purged_at=now,
        result_text=None,
        result_segments=None,
    )
    j3 = _make_job(user_id="bob", status="completed", created_at=now)
    store = _InMemoryStore(jobs={j1.id: j1, j2.id: j2, j_purged.id: j_purged, j3.id: j3})
    s3 = _FakeS3Storage()
    rmq = _FakeRabbitMQClient()

    app_alice = _build_app(store=store, s3=s3, rmq=rmq, user_id="alice")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_alice),
        base_url="http://test",
    ) as client:
        list_resp = await client.get("/v1/transcriptions?limit=1&offset=0")
        assert list_resp.status_code == 200
        payload = list_resp.json()
        assert payload["total"] == 3
        assert len(payload["items"]) == 1
        assert payload["items"][0]["job_id"] == str(j_purged.id)

        filtered = await client.get("/v1/transcriptions?status=queued")
        assert filtered.status_code == 200
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["job_id"] == str(j2.id)

        # include_media_url=true returns presigned URL when media exists; transcript_purged_at None.
        detail_1 = await client.get(f"/v1/transcriptions/{j1.id}?include_media_url=true")
        assert detail_1.status_code == 200
        d1 = detail_1.json()
        assert d1["media_url"].startswith("http://localhost:8333/asr-media/")
        assert d1["transcript_purged_at"] is None

        # Purged job exposes non-null transcript_purged_at so UI distinguishes purged vs empty.
        detail_purged = await client.get(f"/v1/transcriptions/{j_purged.id}")
        assert detail_purged.status_code == 200
        dp = detail_purged.json()
        assert dp["transcript_purged_at"] is not None
        assert dp["text"] is None
        assert dp["segments"] is None

        # media_deleted_at is set on j2 -> media_url must be None.
        detail_2 = await client.get(f"/v1/transcriptions/{j2.id}?include_media_url=true")
        assert detail_2.status_code == 200
        assert detail_2.json()["media_url"] is None

        # Alice cannot read Bob's job.
        forbidden = await client.get(f"/v1/transcriptions/{j3.id}")
        assert forbidden.status_code == 404


async def test_export_transcription_409_410_rfc8187_and_txt_timestamps() -> None:
    queued_job = _make_job(user_id="alice", status="queued")
    purged_job = _make_job(
        user_id="alice",
        status="completed",
        transcript_purged_at=datetime.now(tz=UTC),
        result_text=None,
        result_segments=None,
    )
    ready_job = _make_job(
        user_id="alice",
        status="completed",
        original_filename="\u0437\u0430\u043f\u0438\u0441\u044c.wav",
        result_text="First line. Second line.",
        result_segments=[
            {"id": 0, "start": 0.0, "end": 2.0, "text": "First line."},
            {"id": 1, "start": 5.0, "end": 9.0, "text": "Second line."},
        ],
    )
    empty_speech_job = _make_job(
        user_id="alice",
        status="completed",
        original_filename="silence.wav",
        result_text="",
        result_segments=[],
    )
    store = _InMemoryStore(
        jobs={
            queued_job.id: queued_job,
            purged_job.id: purged_job,
            ready_job.id: ready_job,
            empty_speech_job.id: empty_speech_job,
        },
    )
    app = _build_app(store=store, s3=_FakeS3Storage(), rmq=_FakeRabbitMQClient(), user_id="alice")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp_409 = await client.get(f"/v1/transcriptions/{queued_job.id}/export?format=srt")
        assert resp_409.status_code == 409

        resp_410 = await client.get(f"/v1/transcriptions/{purged_job.id}/export?format=txt")
        assert resp_410.status_code == 410

        resp_vtt = await client.get(f"/v1/transcriptions/{ready_job.id}/export?format=vtt")
        assert resp_vtt.status_code == 200
        assert resp_vtt.headers["content-type"].startswith("text/vtt")
        assert 'filename="transcript.vtt"' in resp_vtt.headers["content-disposition"]
        assert "filename*=UTF-8''" in resp_vtt.headers["content-disposition"]
        assert resp_vtt.text.startswith("WEBVTT")

        # format=txt&timestamps=false keeps original plain text export and filename.
        resp_txt_plain = await client.get(
            f"/v1/transcriptions/{ready_job.id}/export?format=txt&timestamps=false",
        )
        assert resp_txt_plain.status_code == 200
        assert 'filename="transcript.txt"' in resp_txt_plain.headers["content-disposition"]
        assert resp_txt_plain.text == "First line. Second line.\n"

        # format=txt&timestamps=true renders grouped paragraphs and _timestamps.txt filename.
        resp_txt_ts = await client.get(
            f"/v1/transcriptions/{ready_job.id}/export?format=txt&timestamps=true",
        )
        assert resp_txt_ts.status_code == 200
        cd_ts = resp_txt_ts.headers["content-disposition"]
        assert 'filename="transcript_timestamps.txt"' in cd_ts
        decoded_name = unquote(cd_ts.split("filename*=UTF-8''", 1)[1])
        assert decoded_name == "\u0437\u0430\u043f\u0438\u0441\u044c_timestamps.txt"
        assert resp_txt_ts.text == (
            "[00:00:00 - 00:00:02]\n"
            "First line.\n\n"
            "[00:00:05 - 00:00:09]\n"
            "Second line.\n"
        )

        # Empty speech completed job returns empty body "" (not a dummy [00:00:00 - 00:00:00]).
        resp_empty_ts = await client.get(
            f"/v1/transcriptions/{empty_speech_job.id}/export?format=txt&timestamps=true",
        )
        assert resp_empty_ts.status_code == 200
        assert resp_empty_ts.text == ""


async def test_delete_transcription_409_processing_and_atomic_pii_webhook_scrub() -> None:
    processing_job = _make_job(user_id="alice", status="processing")
    done_job = _make_job(user_id="alice", status="completed")
    bob_job = _make_job(user_id="bob", status="completed")

    pending_wh = WebhookDelivery(
        id=uuid.uuid4(),
        job_id=done_job.id,
        url="https://hooks.example.com/pending",
        payload_json={"event": "job.completed", "job_id": str(done_job.id)},
        status="pending",
        attempts=0,
        next_attempt_at=datetime.now(tz=UTC),
        created_at=datetime.now(tz=UTC),
        updated_at=datetime.now(tz=UTC),
    )
    delivered_wh = WebhookDelivery(
        id=uuid.uuid4(),
        job_id=done_job.id,
        url="https://hooks.example.com/delivered",
        payload_json={"event": "job.completed", "job_id": str(done_job.id)},
        status="delivered",
        attempts=1,
        next_attempt_at=datetime.now(tz=UTC),
        created_at=datetime.now(tz=UTC),
        updated_at=datetime.now(tz=UTC),
    )

    store = _InMemoryStore(
        jobs={processing_job.id: processing_job, done_job.id: done_job, bob_job.id: bob_job},
        webhooks={pending_wh.id: pending_wh, delivered_wh.id: delivered_wh},
    )
    s3 = _FakeS3Storage()
    s3.uploaded_objects[done_job.s3_input_key] = b"raw-bytes"
    app = _build_app(store=store, s3=s3, rmq=_FakeRabbitMQClient(), user_id="alice")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp_proc = await client.delete(f"/v1/transcriptions/{processing_job.id}")
        assert resp_proc.status_code == 409

        resp_other = await client.delete(f"/v1/transcriptions/{bob_job.id}")
        assert resp_other.status_code == 404

        resp_del = await client.delete(f"/v1/transcriptions/{done_job.id}")
        assert resp_del.status_code == 204

        # Job is no longer visible after soft-delete.
        resp_after = await client.get(f"/v1/transcriptions/{done_job.id}")
        assert resp_after.status_code == 404

    assert done_job.deleted_at is not None
    assert done_job.result_text is None
    assert done_job.result_segments is None
    assert done_job.original_filename == "[deleted]"
    assert done_job.webhook_url is None
    assert done_job.media_deleted_at is not None
    assert done_job.s3_input_key in s3.deleted_keys

    # Pending webhook was cancelled and scrubbed; delivered webhook stays intact.
    assert pending_wh.status == "failed"
    assert pending_wh.url == "[deleted]"
    assert pending_wh.payload_json == {}
    assert pending_wh.last_error == "job_deleted"
    assert delivered_wh.status == "delivered"
    assert delivered_wh.url == "https://hooks.example.com/delivered"


async def test_delete_transcription_defers_s3_cleanup_on_transient_s3_error() -> None:
    done_job = _make_job(user_id="alice", status="completed")
    store = _InMemoryStore(jobs={done_job.id: done_job})
    s3 = _FakeS3Storage(fail_delete=True)
    app = _build_app(store=store, s3=s3, rmq=_FakeRabbitMQClient(), user_id="alice")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.delete(f"/v1/transcriptions/{done_job.id}")
        assert resp.status_code == 204

    assert done_job.deleted_at is not None
    # S3 failed -> media_deleted_at stays None so Sweeper deletes the object later.
    assert done_job.media_deleted_at is None