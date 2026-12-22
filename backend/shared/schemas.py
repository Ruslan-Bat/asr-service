"""Shared Pydantic v2 schemas for HTTP API, RabbitMQ messages, and webhooks."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

JobStatus = Literal["pending", "queued", "processing", "completed", "failed"]
WebhookDeliveryStatus = Literal["pending", "delivered", "failed"]
ExportFormat = Literal["txt", "srt", "vtt", "json"]


class JobQueueMessage(BaseModel):
    """Payload published to RabbitMQ asr.jobs / retry / DLQ."""

    job_id: uuid.UUID
    publish_seq: int = Field(ge=1)


class TranscriptionOptions(BaseModel):
    """Validated transcription options stored in jobs.options_json."""

    vad_filter: bool = True
    word_timestamps: bool = False
    initial_prompt: str | None = None


class WordTimestamp(BaseModel):
    """Word-level timestamp emitted when word_timestamps=True."""

    start: float
    end: float
    word: str
    probability: float | None = None


class TranscriptSegment(BaseModel):
    """Single transcript segment."""

    id: int
    start: float
    end: float
    text: str
    words: list[WordTimestamp] | None = None


class TranscriptionAcceptedResponse(BaseModel):
    """Response returned on POST /v1/transcriptions (202 Accepted or 200 idempotent replay)."""

    job_id: uuid.UUID
    status: JobStatus
    created_at: datetime


class TranscriptionDetailResponse(BaseModel):
    """Detailed transcription status and result payload."""

    model_config = ConfigDict(from_attributes=False)

    job_id: uuid.UUID
    status: JobStatus
    original_filename: str
    content_type: str
    file_size_bytes: int
    language: str | None
    detected_language: str | None
    language_probability: float | None
    duration_sec: float | None
    processing_time_sec: float | None
    text: str | None
    segments: list[TranscriptSegment] | None
    error_code: str | None
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime
    transcript_purged_at: datetime | None = None
    media_url: str | None = None


class TranscriptionListItem(BaseModel):
    """Summary entry for GET /v1/transcriptions."""

    job_id: uuid.UUID
    status: JobStatus
    original_filename: str
    content_type: str
    file_size_bytes: int
    language: str | None
    detected_language: str | None
    duration_sec: float | None
    processing_time_sec: float | None
    error_code: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime


class TranscriptionListResponse(BaseModel):
    """Paginated response for GET /v1/transcriptions."""

    items: list[TranscriptionListItem]
    total: int
    limit: int
    offset: int


class ApiKeyCreateRequest(BaseModel):
    """Request body for POST /v1/api-keys."""

    name: str = Field(min_length=1, max_length=128)


class ApiKeyCreateResponse(BaseModel):
    """Response body returning the newly generated plaintext API key once."""

    id: uuid.UUID
    name: str
    key_prefix: str
    api_key: str
    created_at: datetime


class ApiKeyListItem(BaseModel):
    """Non-secret metadata for an existing API key."""

    id: uuid.UUID
    name: str
    key_prefix: str
    is_active: bool
    last_used_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime


class ApiKeyListResponse(BaseModel):
    """Response body for GET /v1/api-keys."""

    items: list[ApiKeyListItem]


class WebhookPayload(BaseModel):
    """Metadata-only webhook payload (contains no speech transcript PII)."""

    event: Literal["job.completed", "job.failed"]
    job_id: uuid.UUID
    status: Literal["completed", "failed"]
    created_at: datetime
    finished_at: datetime
    duration_sec: float | None
    detected_language: str | None
    error_code: str | None
    result_path: str


def build_webhook_payload(
    *,
    job_id: uuid.UUID,
    status: Literal["completed", "failed"],
    created_at: datetime,
    finished_at: datetime,
    duration_sec: float | None,
    detected_language: str | None,
    error_code: str | None,
) -> dict[str, object]:
    """Build a JSON-serializable metadata-only webhook payload dict."""
    event: Literal["job.completed", "job.failed"] = (
        "job.completed" if status == "completed" else "job.failed"
    )
    payload = WebhookPayload(
        event=event,
        job_id=job_id,
        status=status,
        created_at=created_at,
        finished_at=finished_at,
        duration_sec=duration_sec,
        detected_language=detected_language,
        error_code=error_code,
        result_path=f"/v1/transcriptions/{job_id}",
    )
    return payload.model_dump(mode="json")


def compute_request_fingerprint(
    *,
    language: str | None,
    vad_filter: bool,
    word_timestamps: bool,
    initial_prompt: str | None,
    webhook_url: str | None,
) -> str:
    """Compute a deterministic SHA-256 fingerprint of transcription request options."""
    canonical = json.dumps(
        {
            "language": language,
            "vad_filter": vad_filter,
            "word_timestamps": word_timestamps,
            "initial_prompt": initial_prompt,
            "webhook_url": webhook_url,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()