"""True async multipart streaming bridge to S3 using streaming-form-data (no UploadFile)."""

from __future__ import annotations

import os
import re
from collections import deque
from dataclasses import dataclass
from typing import Protocol

from fastapi import HTTPException, Request, status
from streaming_form_data import StreamingFormDataParser
from streaming_form_data.targets import BaseTarget, ValueTarget
from streaming_form_data.validators import MaxSizeValidator, ValidationError

from backend.api.backpressure import InflightByteTracker
from backend.api.metrics import UPLOAD_BYTES_TOTAL
from backend.shared.config import Settings
from backend.shared.languages import is_valid_whisper_language
from backend.shared.logging import get_logger
from backend.shared.security import WebhookValidationError, validate_and_resolve_webhook_url

logger = get_logger(__name__)

MAX_FORM_FIELD_BYTES = 4096
_ALLOWED_EXACT_MIME_TYPES = frozenset({"application/octet-stream"})
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


class MultipartS3Client(Protocol):
    """Minimal S3 client protocol required by the streaming uploader."""

    async def create_multipart_upload(self, key: str, content_type: str) -> str: ...

    async def upload_part(
        self,
        *,
        key: str,
        upload_id: str,
        part_number: int,
        body: bytes,
    ) -> str: ...

    async def complete_multipart_upload(
        self,
        *,
        key: str,
        upload_id: str,
        parts: list[dict[str, object]],
    ) -> None: ...

    async def abort_multipart_upload(self, *, key: str, upload_id: str) -> None: ...

    async def delete_object(self, key: str) -> None: ...


class PayloadTooLargeError(Exception):
    """Raised synchronously by ChunkedBufferTarget when streamed bytes exceed the limit."""


class ChunkedBufferTarget(BaseTarget):
    """Sync streaming-form-data target that buffers exact S3 multipart chunks without I/O."""

    def __init__(self, *, max_size_bytes: int, chunk_size_bytes: int) -> None:
        super().__init__()
        self._max_size_bytes = max_size_bytes
        self._chunk_size_bytes = chunk_size_bytes
        self._buffer = bytearray()
        self.ready_parts: deque[bytes] = deque()
        self.total_bytes: int = 0
        self.file_seen: bool = False

    def on_start(self) -> None:
        self.file_seen = True

    def on_data_received(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self.total_bytes + len(chunk) > self._max_size_bytes:
            raise PayloadTooLargeError
        self.total_bytes += len(chunk)
        self._buffer.extend(chunk)
        while len(self._buffer) >= self._chunk_size_bytes:
            self.ready_parts.append(bytes(self._buffer[: self._chunk_size_bytes]))
            del self._buffer[: self._chunk_size_bytes]

    def drain_remainder(self) -> bytes:
        """Return and clear any remaining buffered tail bytes after stream completion."""
        if not self._buffer:
            return b""
        remainder = bytes(self._buffer)
        self._buffer.clear()
        return remainder


@dataclass(frozen=True, slots=True)
class StreamedUploadResult:
    """Validated metadata and form options produced by streaming a transcription upload."""

    s3_input_key: str
    original_filename: str
    content_type: str
    file_size_bytes: int
    language: str | None
    vad_filter: bool
    word_timestamps: bool
    initial_prompt: str | None
    webhook_url: str | None


def is_allowed_upload_mime(content_type: str) -> bool:
    """Primary MIME filter allowing audio/*, video/*, and application/octet-stream."""
    normalized = content_type.split(";", 1)[0].strip().lower()
    if not normalized:
        return True
    if normalized in _ALLOWED_EXACT_MIME_TYPES:
        return True
    return normalized.startswith(("audio/", "video/"))


def _sanitize_filename(raw_filename: str | None) -> str:
    if not raw_filename:
        return "upload.bin"
    base = os.path.basename(raw_filename.replace("\\", "/"))
    cleaned = _CONTROL_CHARS_RE.sub("", base).strip()
    if not cleaned:
        return "upload.bin"
    return cleaned[:512]


def _parse_bool_field(raw_value: bytes, *, field_name: str, default: bool) -> bool:
    if not raw_value:
        return default
    text_val = raw_value.decode("utf-8", errors="strict").strip().lower()
    if not text_val:
        return default
    if text_val in {"true", "1", "yes", "on"}:
        return True
    if text_val in {"false", "0", "no", "off"}:
        return False
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail=f"Invalid boolean value for '{field_name}': {text_val!r}",
    )


def _decode_optional_str(raw_value: bytes, *, field_name: str) -> str | None:
    if not raw_value:
        return None
    try:
        decoded = raw_value.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Field '{field_name}' must be valid UTF-8",
        ) from exc
    return decoded or None


def check_request_headers_for_upload(request: Request, settings: Settings) -> int | None:
    """Validate Content-Type and early Content-Length before streaming begins."""
    content_type = request.headers.get("content-type", "")
    if not content_type.lower().startswith("multipart/form-data"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Content-Type must be multipart/form-data",
        )

    raw_content_length = request.headers.get("content-length")
    if raw_content_length is None:
        return None

    try:
        content_length = int(raw_content_length)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Content-Length header",
        ) from exc

    if content_length < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Negative Content-Length header",
        )

    max_allowed_with_overhead = (
        settings.max_upload_size_bytes + settings.multipart_overhead_bytes
    )
    if content_length > max_allowed_with_overhead:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=(
                f"Upload exceeds maximum allowed size of {settings.max_upload_size_bytes} bytes"
            ),
        )
    return content_length


async def stream_multipart_to_s3(
    *,
    request: Request,
    s3_client: MultipartS3Client,
    s3_input_key: str,
    settings: Settings,
    byte_tracker: InflightByteTracker | None = None,
) -> StreamedUploadResult:
    """Stream multipart/form-data directly into S3 multipart upload without disk spooling."""
    check_request_headers_for_upload(request, settings)

    headers_dict = {"Content-Type": request.headers["content-type"]}
    parser = StreamingFormDataParser(headers=headers_dict)

    file_target = ChunkedBufferTarget(
        max_size_bytes=settings.max_upload_size_bytes,
        chunk_size_bytes=settings.s3_multipart_chunk_size_bytes,
    )
    language_target = ValueTarget(validator=MaxSizeValidator(MAX_FORM_FIELD_BYTES))
    vad_filter_target = ValueTarget(validator=MaxSizeValidator(MAX_FORM_FIELD_BYTES))
    word_timestamps_target = ValueTarget(validator=MaxSizeValidator(MAX_FORM_FIELD_BYTES))
    initial_prompt_target = ValueTarget(validator=MaxSizeValidator(MAX_FORM_FIELD_BYTES))
    webhook_url_target = ValueTarget(validator=MaxSizeValidator(MAX_FORM_FIELD_BYTES))

    parser.register("file", file_target)
    parser.register("language", language_target)
    parser.register("vad_filter", vad_filter_target)
    parser.register("word_timestamps", word_timestamps_target)
    parser.register("initial_prompt", initial_prompt_target)
    parser.register("webhook_url", webhook_url_target)

    upload_id: str | None = None
    completed = False
    parts: list[dict[str, object]] = []
    part_number = 0
    resolved_content_type = "application/octet-stream"

    async def _flush_part(body: bytes) -> None:
        nonlocal upload_id, part_number, resolved_content_type
        if upload_id is None:
            raw_ct = file_target.multipart_content_type
            resolved_content_type = (
                str(raw_ct).split(";", 1)[0].strip().lower()
                if raw_ct
                else "application/octet-stream"
            )
            if not is_allowed_upload_mime(resolved_content_type):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Unsupported file MIME type: {resolved_content_type!r}",
                )
            upload_id = await s3_client.create_multipart_upload(
                s3_input_key,
                resolved_content_type,
            )

        part_number += 1
        etag = await s3_client.upload_part(
            key=s3_input_key,
            upload_id=upload_id,
            part_number=part_number,
            body=body,
        )
        parts.append({"PartNumber": part_number, "ETag": etag})

    try:
        async for chunk in request.stream():
            if not chunk:
                continue
            if byte_tracker is not None:
                byte_tracker.add(len(chunk))
            UPLOAD_BYTES_TOTAL.inc(len(chunk))

            try:
                parser.data_received(chunk)
            except PayloadTooLargeError as exc:
                raise HTTPException(
                    status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                    detail=(
                        f"File exceeds maximum allowed size of "
                        f"{settings.max_upload_size_bytes} bytes"
                    ),
                ) from exc
            except ValidationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Form field exceeds maximum allowed length (4096 bytes)",
                ) from exc
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Malformed multipart/form-data payload",
                ) from exc

            while file_target.ready_parts:
                part_body = file_target.ready_parts.popleft()
                await _flush_part(part_body)

        if not file_target.file_seen or file_target.total_bytes == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Missing or empty 'file' field in multipart upload",
            )

        remainder = file_target.drain_remainder()
        if remainder:
            await _flush_part(remainder)

        assert upload_id is not None
        await s3_client.complete_multipart_upload(
            key=s3_input_key,
            upload_id=upload_id,
            parts=parts,
        )
        completed = True
    except BaseException:
        if upload_id is not None and not completed:
            try:
                await s3_client.abort_multipart_upload(key=s3_input_key, upload_id=upload_id)
            except Exception as abort_exc:
                logger.warning(
                    "s3_abort_multipart_failed",
                    s3_key=s3_input_key,
                    upload_id=upload_id,
                    error=str(abort_exc),
                )
        raise

    # Post-stream validation of text form fields; delete completed S3 object on any error.
    try:
        language = _decode_optional_str(language_target.value, field_name="language")
        if language is not None:
            language = language.lower()
            if not is_valid_whisper_language(language):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Unsupported Whisper language code: {language!r}",
                )

        vad_filter = _parse_bool_field(
            vad_filter_target.value,
            field_name="vad_filter",
            default=True,
        )
        word_timestamps = _parse_bool_field(
            word_timestamps_target.value,
            field_name="word_timestamps",
            default=False,
        )
        initial_prompt = _decode_optional_str(
            initial_prompt_target.value,
            field_name="initial_prompt",
        )
        if (
            initial_prompt is not None
            and len(initial_prompt) > settings.max_initial_prompt_chars
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"initial_prompt exceeds maximum length of "
                    f"{settings.max_initial_prompt_chars} characters"
                ),
            )

        webhook_url = _decode_optional_str(webhook_url_target.value, field_name="webhook_url")
        if webhook_url is not None:
            try:
                await validate_and_resolve_webhook_url(
                    webhook_url,
                    allow_http=settings.webhook_allow_http,
                )
            except WebhookValidationError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Invalid webhook_url: {exc}",
                ) from exc
    except BaseException:
        try:
            await s3_client.delete_object(s3_input_key)
        except Exception as delete_exc:
            logger.warning(
                "s3_post_validation_cleanup_failed",
                s3_key=s3_input_key,
                error=str(delete_exc),
            )
        raise

    original_filename = _sanitize_filename(
        str(file_target.multipart_filename) if file_target.multipart_filename else None,
    )
    return StreamedUploadResult(
        s3_input_key=s3_input_key,
        original_filename=original_filename,
        content_type=resolved_content_type,
        file_size_bytes=file_target.total_bytes,
        language=language,
        vad_filter=vad_filter,
        word_timestamps=word_timestamps,
        initial_prompt=initial_prompt,
        webhook_url=webhook_url,
    )