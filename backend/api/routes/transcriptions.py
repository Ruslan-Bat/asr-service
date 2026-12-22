"""Transcription endpoints (/v1/transcriptions*) with streaming upload, idempotency, and export."""

from __future__ import annotations

import uuid
from typing import Annotated, cast

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy import func, select, update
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
from backend.api.export import export_transcript
from backend.api.rate_limit import RateLimiter
from backend.api.streaming import check_request_headers_for_upload, stream_multipart_to_s3
from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import Job, WebhookDelivery
from backend.shared.rabbitmq import RabbitMQClient
from backend.shared.s3 import S3Storage, build_s3_input_key
from backend.shared.schemas import (
    ExportFormat,
    JobStatus,
    TranscriptionAcceptedResponse,
    TranscriptionDetailResponse,
    TranscriptionListItem,
    TranscriptionListResponse,
    TranscriptSegment,
    compute_request_fingerprint,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/transcriptions", tags=["transcriptions"])

MAX_IDEMPOTENCY_KEY_CHARS = 128


def _normalize_idempotency_key(raw_key: str | None) -> str | None:
    if raw_key is None:
        return None
    stripped = raw_key.strip()
    if not stripped:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idempotency-Key header must not be blank",
        )
    if len(stripped) > MAX_IDEMPOTENCY_KEY_CHARS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Idempotency-Key exceeds maximum length of {MAX_IDEMPOTENCY_KEY_CHARS}",
        )
    return stripped


async def _find_active_job_by_idempotency_key(
    session: AsyncSession,
    *,
    user_id: str,
    idempotency_key: str,
) -> Job | None:
    result = await session.execute(
        select(Job).where(
            Job.user_id == user_id,
            Job.idempotency_key == idempotency_key,
            Job.deleted_at.is_(None),
        ),
    )
    return result.scalar_one_or_none()


async def _get_owned_job_or_404(
    session: AsyncSession,
    *,
    job_id: uuid.UUID,
    user_id: str,
) -> Job:
    result = await session.execute(
        select(Job).where(
            Job.id == job_id,
            Job.user_id == user_id,
            Job.deleted_at.is_(None),
        ),
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transcription job not found",
        )
    return job


@router.post(
    "",
    response_model=TranscriptionAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_transcription(
    request: Request,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    settings: Annotated[Settings, Depends(get_app_settings)],
    s3_storage: Annotated[S3Storage, Depends(get_s3_storage)],
    rabbitmq_client: Annotated[RabbitMQClient, Depends(get_rabbitmq_client)],
    backpressure: Annotated[BackpressureController, Depends(get_backpressure_controller)],
    rate_limiter: Annotated[RateLimiter, Depends(get_rate_limiter)],
    idempotency_key_header: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> JSONResponse:
    """Stream an audio/video upload directly into S3, persist a job, and enqueue it."""
    idempotency_key = _normalize_idempotency_key(idempotency_key_header)
    content_length_hint = check_request_headers_for_upload(request, settings)

    await rate_limiter.check_and_consume(session, f"user:{principal.user_id}")

    # Pre-check Idempotency-Key before touching upload semaphore or streaming to S3.
    if idempotency_key is not None:
        existing = await _find_active_job_by_idempotency_key(
            session,
            user_id=principal.user_id,
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            if (
                content_length_hint is not None
                and existing.content_length_hint is not None
                and content_length_hint != existing.content_length_hint
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key already used with a different payload size",
                )
            replay_body = TranscriptionAcceptedResponse(
                job_id=existing.id,
                status=cast(JobStatus, existing.status),
                created_at=existing.created_at,
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content=replay_body.model_dump(mode="json"),
            )

    job_id = uuid.uuid4()
    s3_input_key = build_s3_input_key(job_id)

    async with backpressure.upload_slot(session) as byte_tracker:
        upload = await stream_multipart_to_s3(
            request=request,
            s3_client=s3_storage,
            s3_input_key=s3_input_key,
            settings=settings,
            byte_tracker=byte_tracker,
        )

    fingerprint = compute_request_fingerprint(
        language=upload.language,
        vad_filter=upload.vad_filter,
        word_timestamps=upload.word_timestamps,
        initial_prompt=upload.initial_prompt,
        webhook_url=upload.webhook_url,
    )

    job = Job(
        id=job_id,
        user_id=principal.user_id,
        api_key_id=principal.api_key_id,
        idempotency_key=idempotency_key,
        request_fingerprint=fingerprint,
        content_length_hint=content_length_hint,
        status="pending",
        original_filename=upload.original_filename,
        content_type=upload.content_type,
        file_size_bytes=upload.file_size_bytes,
        s3_input_key=upload.s3_input_key,
        language=upload.language,
        options_json={
            "vad_filter": upload.vad_filter,
            "word_timestamps": upload.word_timestamps,
            "initial_prompt": upload.initial_prompt,
        },
        webhook_url=upload.webhook_url,
        publish_seq=1,
    )
    session.add(job)

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        try:
            await s3_storage.delete_object(s3_input_key)
        except Exception as delete_exc:
            logger.warning(
                "idempotency_race_s3_cleanup_failed",
                s3_key=s3_input_key,
                error=str(delete_exc),
            )

        if idempotency_key is not None:
            existing = await _find_active_job_by_idempotency_key(
                session,
                user_id=principal.user_id,
                idempotency_key=idempotency_key,
            )
            if existing is not None:
                same_request = (
                    existing.request_fingerprint == fingerprint
                    and existing.original_filename == upload.original_filename
                    and existing.file_size_bytes == upload.file_size_bytes
                )
                if same_request:
                    replay_body = TranscriptionAcceptedResponse(
                        job_id=existing.id,
                        status=cast(JobStatus, existing.status),
                        created_at=existing.created_at,
                    )
                    return JSONResponse(
                        status_code=status.HTTP_200_OK,
                        content=replay_body.model_dump(mode="json"),
                    )
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key already used with different request options or file",
                ) from None

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Conflicting transcription request",
        ) from None

    await session.refresh(job)

    effective_status: JobStatus = "pending"
    try:
        await rabbitmq_client.publish_job(job.id, job.publish_seq)
    except Exception as pub_exc:
        logger.warning(
            "rabbitmq_publish_failed_job_remains_pending",
            job_id=str(job.id),
            error=str(pub_exc),
        )
    else:
        upd_result = await session.execute(
            update(Job)
            .where(
                Job.id == job.id,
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
        updated_id = upd_result.scalar_one_or_none()
        await session.commit()
        if updated_id is not None:
            effective_status = "queued"
        else:
            current_status_res = await session.execute(
                select(Job.status).where(Job.id == job.id),
            )
            current_status = current_status_res.scalar_one_or_none()
            effective_status = (
                cast(JobStatus, current_status) if current_status is not None else "queued"
            )

    accepted = TranscriptionAcceptedResponse(
        job_id=job.id,
        status=effective_status,
        created_at=job.created_at,
    )
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=accepted.model_dump(mode="json"),
    )


@router.get("", response_model=TranscriptionListResponse)
async def list_transcriptions(
    principal: Annotated[AuthenticatedPrincipal, Depends(require_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    status_filter: Annotated[JobStatus | None, Query(alias="status")] = None,
) -> TranscriptionListResponse:
    """List non-deleted transcription jobs owned by the caller in reverse chronological order."""
    conditions = [
        Job.user_id == principal.user_id,
        Job.deleted_at.is_(None),
    ]
    if status_filter is not None:
        conditions.append(Job.status == status_filter)

    total_result = await session.execute(
        select(func.count(Job.id)).where(*conditions),
    )
    total = int(total_result.scalar_one())

    items_result = await session.execute(
        select(Job)
        .where(*conditions)
        .order_by(Job.created_at.desc())
        .limit(limit)
        .offset(offset),
    )
    jobs = items_result.scalars().all()

    return TranscriptionListResponse(
        items=[
            TranscriptionListItem(
                job_id=job.id,
                status=cast(JobStatus, job.status),
                original_filename=job.original_filename,
                content_type=job.content_type,
                file_size_bytes=job.file_size_bytes,
                language=job.language,
                detected_language=job.detected_language,
                duration_sec=job.duration_sec,
                processing_time_sec=job.processing_time_sec,
                error_code=job.error_code,
                created_at=job.created_at,
                started_at=job.started_at,
                finished_at=job.finished_at,
                updated_at=job.updated_at,
            )
            for job in jobs
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{job_id}", response_model=TranscriptionDetailResponse)
async def get_transcription(
    job_id: uuid.UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    s3_storage: Annotated[S3Storage, Depends(get_s3_storage)],
    include_media_url: Annotated[bool, Query()] = False,
) -> TranscriptionDetailResponse:
    """Return transcription metadata, timestamps, transcript, and optional presigned media URL."""
    job = await _get_owned_job_or_404(session, job_id=job_id, user_id=principal.user_id)

    media_url: str | None = None
    if include_media_url and job.media_deleted_at is None:
        media_url = await s3_storage.generate_presigned_get_url(job.s3_input_key)

    segments: list[TranscriptSegment] | None = None
    if job.result_segments is not None:
        segments = [TranscriptSegment.model_validate(seg) for seg in job.result_segments]

    return TranscriptionDetailResponse(
        job_id=job.id,
        status=cast(JobStatus, job.status),
        original_filename=job.original_filename,
        content_type=job.content_type,
        file_size_bytes=job.file_size_bytes,
        language=job.language,
        detected_language=job.detected_language,
        language_probability=job.language_probability,
        duration_sec=job.duration_sec,
        processing_time_sec=job.processing_time_sec,
        text=job.result_text,
        segments=segments,
        error_code=job.error_code,
        error_message=job.error_message,
        created_at=job.created_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        updated_at=job.updated_at,
        transcript_purged_at=job.transcript_purged_at,
        media_url=media_url,
    )


@router.get("/{job_id}/export")
async def export_transcription(
    job_id: uuid.UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    export_format: Annotated[ExportFormat, Query(alias="format")] = "txt",
    timestamps: Annotated[bool, Query()] = False,
) -> Response:
    """Export a completed transcript as txt, srt, vtt, or json with RFC 8187 Content-Disposition."""
    job = await _get_owned_job_or_404(session, job_id=job_id, user_id=principal.user_id)

    if job.status != "completed":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot export job in status '{job.status}'; job must be completed",
        )

    if job.transcript_purged_at is not None:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="Transcript text has been purged under data retention policy",
        )

    exported = export_transcript(
        fmt=export_format,
        job_id=job.id,
        original_filename=job.original_filename,
        language=job.language,
        detected_language=job.detected_language,
        language_probability=job.language_probability,
        duration_sec=job.duration_sec,
        text=job.result_text,
        raw_segments=job.result_segments,
        timestamps=timestamps,
    )
    return Response(
        content=exported.content,
        media_type=exported.media_type,
        headers={"Content-Disposition": exported.content_disposition},
    )


@router.delete(
    "/{job_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_transcription(
    job_id: uuid.UUID,
    principal: Annotated[AuthenticatedPrincipal, Depends(require_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    s3_storage: Annotated[S3Storage, Depends(get_s3_storage)],
) -> Response:
    """Soft-delete a job, scrub PII, cancel pending webhooks atomically, and best-effort wipe S3."""
    job = await _get_owned_job_or_404(session, job_id=job_id, user_id=principal.user_id)
    if job.status == "processing":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete a transcription job while it is actively processing",
        )

    s3_key = job.s3_input_key
    media_already_deleted = job.media_deleted_at is not None

    # Atomic single transaction: soft-delete + PII scrub + cancel/scrub pending webhooks.
    delete_res = await session.execute(
        update(Job)
        .where(
            Job.id == job.id,
            Job.user_id == principal.user_id,
            Job.deleted_at.is_(None),
            Job.status != "processing",
        )
        .values(
            result_text=None,
            result_segments=None,
            original_filename="[deleted]",
            webhook_url=None,
            deleted_at=func.now(),
            updated_at=func.now(),
        )
        .returning(Job.id),
    )
    deleted_id = delete_res.scalar_one_or_none()
    if deleted_id is None:
        await session.rollback()
        refreshed = await session.execute(
            select(Job.status, Job.deleted_at).where(
                Job.id == job.id,
                Job.user_id == principal.user_id,
            ),
        )
        row = refreshed.one_or_none()
        if row is not None and row[1] is None and row[0] == "processing":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot delete a transcription job while it is actively processing",
            )
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Transcription job not found",
        )

    await session.execute(
        update(WebhookDelivery)
        .where(
            WebhookDelivery.job_id == job.id,
            WebhookDelivery.status == "pending",
        )
        .values(
            status="failed",
            url="[deleted]",
            payload_json={},
            last_error="job_deleted",
            updated_at=func.now(),
        ),
    )
    await session.commit()

    # Best-effort S3 deletion; Sweeper cleans up on transient S3 failure.
    if not media_already_deleted:
        try:
            await s3_storage.delete_object(s3_key)
        except Exception as s3_exc:
            logger.warning(
                "delete_transcription_s3_cleanup_deferred",
                job_id=str(job.id),
                s3_key=s3_key,
                error=str(s3_exc),
            )
        else:
            await session.execute(
                update(Job)
                .where(Job.id == job.id, Job.media_deleted_at.is_(None))
                .values(media_deleted_at=func.now(), updated_at=func.now()),
            )
            await session.commit()

    return Response(status_code=status.HTTP_204_NO_CONTENT)