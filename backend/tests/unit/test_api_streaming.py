"""Unit tests for sync/async streaming multipart uploader to S3 without UploadFile."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from backend.api.backpressure import BackpressureController, InflightByteTracker
from backend.api.streaming import (
    ChunkedBufferTarget,
    PayloadTooLargeError,
    check_request_headers_for_upload,
    stream_multipart_to_s3,
)
from backend.shared.config import Settings
from backend.shared.rabbitmq import ASR_JOBS_QUEUE


class _FakeS3MultipartClient:
    def __init__(self) -> None:
        self.created: list[tuple[str, str]] = []
        self.parts: list[tuple[str, str, int, bytes]] = []
        self.completed: list[tuple[str, str, list[dict[str, object]]]] = []
        self.aborted: list[tuple[str, str]] = []
        self.deleted: list[str] = []

    async def create_multipart_upload(self, key: str, content_type: str) -> str:
        self.created.append((key, content_type))
        return "upload-1"

    async def upload_part(
        self,
        *,
        key: str,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> str:
        self.parts.append((key, upload_id, part_number, body))
        return f'"etag-{part_number}"'

    async def complete_multipart_upload(
        self,
        *,
        key: str,
        upload_id: str,
        parts: list[dict[str, object]],
    ) -> None:
        self.completed.append((key, upload_id, parts))

    async def abort_multipart_upload(self, *, key: str, upload_id: str) -> None:
        self.aborted.append((key, upload_id))

    async def delete_object(self, key: str) -> None:
        self.deleted.append(key)


class _DummyQueueProvider:
    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int:
        return 0


def _build_multipart_body(
    *,
    boundary: str,
    file_bytes: bytes | None = b"audio-data",
    filename: str = "sample.wav",
    file_content_type: str = "audio/wav",
    fields: dict[str, str] | None = None,
) -> bytes:
    chunks: list[bytes] = []
    if file_bytes is not None:
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                f"Content-Type: {file_content_type}\r\n\r\n"
            ).encode(),
        )
        chunks.append(file_bytes)
        chunks.append(b"\r\n")

    for name, value in (fields or {}).items():
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            ).encode(),
        )

    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks)


def _make_streaming_request(
    body: bytes,
    *,
    boundary: str,
    chunk_size: int = 256,
    content_length_header: str | None = None,
    content_type_override: str | None = None,
) -> Request:
    headers: list[tuple[bytes, bytes]] = [
        (
            b"content-type",
            (content_type_override or f"multipart/form-data; boundary={boundary}").encode(
                "latin-1"
            ),
        ),
    ]
    if content_length_header is not None:
        headers.append((b"content-length", content_length_header.encode("latin-1")))

    offset = 0

    async def receive() -> dict[str, Any]:
        nonlocal offset
        if offset >= len(body):
            return {"type": "http.request", "body": b"", "more_body": False}
        piece = body[offset : offset + chunk_size]
        offset += chunk_size
        return {"type": "http.request", "body": piece, "more_body": offset < len(body)}

    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/v1/transcriptions",
        "headers": headers,
        "query_string": b"",
    }
    return Request(scope, receive=receive)


def test_chunked_buffer_target_splits_exact_8mb_s3_chunks() -> None:
    eight_mb = 8 * 1024 * 1024
    target = ChunkedBufferTarget(max_size_bytes=524_288_000, chunk_size_bytes=eight_mb)
    target.on_start()

    one_mb = b"a" * (1024 * 1024)
    for _ in range(17):
        target.on_data_received(one_mb)

    assert len(target.ready_parts) == 2
    assert len(target.ready_parts[0]) == eight_mb
    assert len(target.ready_parts[1]) == eight_mb
    remainder = target.drain_remainder()
    assert len(remainder) == 1024 * 1024
    assert target.total_bytes == 17 * 1024 * 1024


def test_chunked_buffer_target_raises_on_single_byte_over_limit() -> None:
    target = ChunkedBufferTarget(max_size_bytes=10, chunk_size_bytes=8)
    target.on_start()
    target.on_data_received(b"1234567890")
    with pytest.raises(PayloadTooLargeError):
        target.on_data_received(b"x")


def test_early_content_length_allows_500mb_plus_multipart_overhead_and_rejects_plus_one() -> None:
    settings = Settings(
        max_upload_size_bytes=524_288_000,
        multipart_overhead_bytes=65_536,
    )
    boundary = "testboundary"

    exact_limit = settings.max_upload_size_bytes + settings.multipart_overhead_bytes
    ok_req = _make_streaming_request(
        b"",
        boundary=boundary,
        content_length_header=str(exact_limit),
    )
    assert check_request_headers_for_upload(ok_req, settings) == exact_limit

    over_req = _make_streaming_request(
        b"",
        boundary=boundary,
        content_length_header=str(exact_limit + 1),
    )
    with pytest.raises(HTTPException) as exc_info:
        check_request_headers_for_upload(over_req, settings)
    assert exc_info.value.status_code == 413


async def test_stream_multipart_to_s3_uploads_multiple_parts_and_parses_options() -> None:
    boundary = "bnd123"
    payload = b"0123456789" * 250  # 2500 bytes
    body = _build_multipart_body(
        boundary=boundary,
        file_bytes=payload,
        filename="../nested/meeting.mp3",
        file_content_type="audio/mpeg",
        fields={
            "language": "RU",
            "vad_filter": "false",
            "word_timestamps": "true",
            "initial_prompt": "Kubernetes, PostgreSQL",
        },
    )
    request = _make_streaming_request(body, boundary=boundary, chunk_size=300)
    s3 = _FakeS3MultipartClient()
    settings = Settings(
        max_upload_size_bytes=10_000,
        s3_multipart_chunk_size_bytes=5_242_880,
    )
    # Override chunk threshold on the Settings object for fast in-memory multi-part verification.
    object.__setattr__(settings, "s3_multipart_chunk_size_bytes", 1024)

    controller = BackpressureController(settings, _DummyQueueProvider())
    tracker = InflightByteTracker(controller)
    s3_key = f"raw/2026/12/13/{uuid.uuid4()}/source"

    result = await stream_multipart_to_s3(
        request=request,
        s3_client=s3,
        s3_input_key=s3_key,
        settings=settings,
        byte_tracker=tracker,
    )

    assert result.s3_input_key == s3_key
    assert result.original_filename == "meeting.mp3"
    assert result.content_type == "audio/mpeg"
    assert result.file_size_bytes == 2500
    assert result.language == "ru"
    assert result.vad_filter is False
    assert result.word_timestamps is True
    assert result.initial_prompt == "Kubernetes, PostgreSQL"
    assert result.webhook_url is None

    assert len(s3.created) == 1
    assert [len(part[3]) for part in s3.parts] == [1024, 1024, 452]
    assert b"".join(part[3] for part in s3.parts) == payload
    assert len(s3.completed) == 1
    assert s3.aborted == []
    assert s3.deleted == []
    assert controller.inflight_bytes == len(body)
    tracker.release()
    assert controller.inflight_bytes == 0


async def test_stream_multipart_midstream_413_aborts_s3_multipart_upload() -> None:
    boundary = "bnd413"
    # 2049 bytes exceeds max_upload_size_bytes=2048 by 1 byte after first 1024-byte part uploads.
    body = _build_multipart_body(boundary=boundary, file_bytes=b"x" * 2049)
    request = _make_streaming_request(body, boundary=boundary, chunk_size=512)
    s3 = _FakeS3MultipartClient()
    settings = Settings(max_upload_size_bytes=2048)
    object.__setattr__(settings, "s3_multipart_chunk_size_bytes", 1024)

    with pytest.raises(HTTPException) as exc_info:
        await stream_multipart_to_s3(
            request=request,
            s3_client=s3,
            s3_input_key="raw/2026/12/13/test/source",
            settings=settings,
        )

    assert exc_info.value.status_code == 413
    assert len(s3.created) == 1
    assert len(s3.aborted) == 1
    assert s3.completed == []


async def test_stream_multipart_empty_or_missing_file_returns_400_without_complete() -> None:
    boundary = "bnd400"
    settings = Settings()

    empty_body = _build_multipart_body(boundary=boundary, file_bytes=b"")
    s3_empty = _FakeS3MultipartClient()
    with pytest.raises(HTTPException) as exc_empty:
        await stream_multipart_to_s3(
            request=_make_streaming_request(empty_body, boundary=boundary),
            s3_client=s3_empty,
            s3_input_key="raw/2026/12/13/empty/source",
            settings=settings,
        )
    assert exc_empty.value.status_code == 400
    assert s3_empty.created == []
    assert s3_empty.completed == []

    missing_body = _build_multipart_body(
        boundary=boundary,
        file_bytes=None,
        fields={"language": "en"},
    )
    s3_missing = _FakeS3MultipartClient()
    with pytest.raises(HTTPException) as exc_missing:
        await stream_multipart_to_s3(
            request=_make_streaming_request(missing_body, boundary=boundary),
            s3_client=s3_missing,
            s3_input_key="raw/2026/12/13/missing/source",
            settings=settings,
        )
    assert exc_missing.value.status_code == 400
    assert s3_missing.created == []
    assert s3_missing.completed == []


async def test_stream_multipart_post_validation_422_deletes_s3_object() -> None:
    boundary = "bnd422"
    settings = Settings(webhook_allow_http=False)
    s3_key = "raw/2026/12/13/cleanup/source"

    for invalid_fields in (
        {"language": "klingon"},
        {"vad_filter": "not-a-bool"},
        {"initial_prompt": "a" * 501},
        {"webhook_url": "https://127.0.0.1/callback"},
    ):
        body = _build_multipart_body(
            boundary=boundary,
            file_bytes=b"valid-audio-bytes",
            fields=invalid_fields,
        )
        s3 = _FakeS3MultipartClient()
        with pytest.raises(HTTPException) as exc_info:
            await stream_multipart_to_s3(
                request=_make_streaming_request(body, boundary=boundary),
                s3_client=s3,
                s3_input_key=s3_key,
                settings=settings,
            )
        assert exc_info.value.status_code == 422
        assert len(s3.completed) == 1
        assert s3.deleted == [s3_key]


async def test_stream_multipart_rejects_disallowed_mime_before_s3_upload() -> None:
    boundary = "bndmime"
    body = _build_multipart_body(
        boundary=boundary,
        file_bytes=b"hello world",
        filename="notes.txt",
        file_content_type="text/plain",
    )
    s3 = _FakeS3MultipartClient()
    with pytest.raises(HTTPException) as exc_info:
        await stream_multipart_to_s3(
            request=_make_streaming_request(body, boundary=boundary),
            s3_client=s3,
            s3_input_key="raw/2026/12/13/mime/source",
            settings=Settings(),
        )
    assert exc_info.value.status_code == 422
    assert s3.created == []
    assert s3.completed == []
