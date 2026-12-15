"""Storage, date-bounded orphan S3, stale multipart, rate-limit, and PII transcript cleanup."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import Job, RateLimit
from backend.shared.s3 import MultipartUploadInfo, S3ObjectInfo, extract_job_id_from_s3_key
from backend.sweeper.locks import (
    LOCK_DB_HOUSEKEEPING,
    LOCK_ORPHAN_SCAN,
    LOCK_STORAGE_CLEANUP,
    DedicatedAdvisoryLock,
    try_advisory_xact_lock,
)
from backend.sweeper.metrics import SWEEPER_S3_DELETED_OBJECTS_TOTAL

logger = get_logger(__name__)

_CLEANUP_BATCH_LIMIT = 200
_DB_EXISTENCE_CHUNK_SIZE = 200


class SweeperS3Client(Protocol):
    """Minimal S3 client interface required by cleanup routines."""

    async def delete_object(self, key: str) -> None: ...

    async def list_objects_by_prefix(self, prefix: str) -> list[S3ObjectInfo]: ...

    async def list_multipart_uploads(self, prefix: str = "raw/") -> list[MultipartUploadInfo]: ...

    async def abort_multipart_upload(self, *, key: str, upload_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class CleanupStats:
    """Summary of one storage & DB cleanup pass."""

    media_deleted: int = 0
    multiparts_aborted: int = 0
    rate_limits_deleted: int = 0
    transcripts_purged: int = 0


@dataclass(frozen=True, slots=True)
class OrphanScanStats:
    """Summary of one date-bounded orphan S3 scan."""

    lock_acquired: bool = False
    prefixes_scanned: int = 0
    objects_checked: int = 0
    orphans_deleted: int = 0


def build_daily_s3_prefixes(lookback_days: int, *, now: datetime | None = None) -> list[str]:
    """Return raw/YYYY/MM/DD/ prefixes covering today back lookback_days - 1 days in UTC."""
    base = datetime.now(tz=UTC) if now is None else now.astimezone(UTC)
    return [
        f"raw/{(base - timedelta(days=offset)):%Y/%m/%d}/"
        for offset in range(max(1, lookback_days))
    ]


class StorageAndPiiCleanupRunner:
    """Handles media retention, orphan S3 scan, multipart abort, rate limits, and PII purge."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        s3_storage: SweeperS3Client,
        advisory_lock: DedicatedAdvisoryLock,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._s3 = s3_storage
        self._advisory_lock = advisory_lock

    async def run_cleanup_cycle(self, *, now: datetime | None = None) -> CleanupStats:
        """Run media retention, multipart abort, rate limit cleanup, and transcript PII purge."""
        media_deleted = 0
        multiparts_aborted = 0

        async with self._advisory_lock.acquire(LOCK_STORAGE_CLEANUP) as acquired:
            if acquired:
                media_deleted = await self._delete_expired_and_deleted_media()
                multiparts_aborted = await self._abort_stale_multiparts(now=now)
            else:
                logger.debug("sweeper_storage_cleanup_lock_busy")

        rate_limits_deleted, transcripts_purged = await self._run_db_housekeeping()

        return CleanupStats(
            media_deleted=media_deleted,
            multiparts_aborted=multiparts_aborted,
            rate_limits_deleted=rate_limits_deleted,
            transcripts_purged=transcripts_purged,
        )

    async def _delete_expired_and_deleted_media(self) -> int:
        retention_interval = text("make_interval(hours => :hours)").bindparams(
            hours=self._settings.media_retention_hours,
        )
        async with self._session_factory() as session:
            rows_res = await session.execute(
                select(Job.id, Job.s3_input_key, Job.deleted_at)
                .where(
                    Job.media_deleted_at.is_(None),
                    or_(
                        Job.deleted_at.is_not(None),
                        (Job.status.in_(("completed", "failed")))
                        & (Job.finished_at < func.now() - retention_interval),
                    ),
                )
                .order_by(Job.finished_at.asc().nulls_first())
                .limit(_CLEANUP_BATCH_LIMIT),
            )
            candidates = list(rows_res.all())

        deleted_count = 0
        for job_id, s3_key, deleted_at in candidates:
            try:
                await self._s3.delete_object(str(s3_key))
            except Exception as exc:
                logger.warning(
                    "sweeper_s3_media_delete_failed",
                    job_id=str(job_id),
                    s3_key=str(s3_key),
                    error=str(exc),
                )
                continue

            async with self._session_factory() as session:
                await session.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.media_deleted_at.is_(None))
                    .values(media_deleted_at=func.now(), updated_at=func.now()),
                )
                await session.commit()

            reason = "deleted_job" if deleted_at is not None else "retention_expired"
            SWEEPER_S3_DELETED_OBJECTS_TOTAL.labels(reason=reason).inc()
            deleted_count += 1

        return deleted_count

    async def _abort_stale_multiparts(self, *, now: datetime | None = None) -> int:
        current_utc = datetime.now(tz=UTC) if now is None else now.astimezone(UTC)
        cutoff = current_utc - timedelta(hours=self._settings.multipart_abort_age_hours)

        try:
            uploads = await self._s3.list_multipart_uploads(prefix="raw/")
        except Exception as exc:
            logger.warning("sweeper_list_multipart_uploads_failed", error=str(exc))
            return 0

        aborted = 0
        for upload in uploads:
            if upload.initiated is None:
                logger.warning(
                    "sweeper_multipart_missing_initiated_timestamp",
                    key=upload.key,
                    upload_id=upload.upload_id,
                )
                continue

            if upload.initiated > cutoff:
                continue

            try:
                await self._s3.abort_multipart_upload(
                    key=upload.key,
                    upload_id=upload.upload_id,
                )
            except Exception as exc:
                logger.warning(
                    "sweeper_abort_multipart_failed",
                    key=upload.key,
                    upload_id=upload.upload_id,
                    error=str(exc),
                )
                continue

            SWEEPER_S3_DELETED_OBJECTS_TOTAL.labels(reason="stale_multipart").inc()
            aborted += 1

        return aborted

    async def _run_db_housekeeping(self) -> tuple[int, int]:
        """Short DB transaction guarded by pg_try_advisory_xact_lock."""
        async with self._session_factory() as session:
            acquired = await try_advisory_xact_lock(session, LOCK_DB_HOUSEKEEPING)
            if not acquired:
                await session.rollback()
                return 0, 0

            rl_res = cast(CursorResult[Any], await session.execute(
                delete(RateLimit).where(RateLimit.expires_at < func.now()),
            ))
            rate_limits_deleted = int(rl_res.rowcount or 0)

            transcripts_purged = 0
            if self._settings.transcript_retention_days > 0:
                retention_interval = text("make_interval(days => :days)").bindparams(
                    days=self._settings.transcript_retention_days,
                )
                purge_res = cast(CursorResult[Any], await session.execute(
                    update(Job)
                    .where(
                        Job.transcript_purged_at.is_(None),
                        Job.result_text.is_not(None),
                        Job.status == "completed",
                        Job.finished_at < func.now() - retention_interval,
                    )
                    .values(
                        result_text=None,
                        result_segments=None,
                        transcript_purged_at=func.now(),
                        updated_at=func.now(),
                    ),
                ))
                transcripts_purged = int(purge_res.rowcount or 0)

            await session.commit()
            return rate_limits_deleted, transcripts_purged

    async def run_orphan_scan_once(self, *, now: datetime | None = None) -> OrphanScanStats:
        """Scan only date-bounded daily prefixes for S3 objects lacking a matching DB job row."""
        current_utc = datetime.now(tz=UTC) if now is None else now.astimezone(UTC)
        cutoff = current_utc - timedelta(hours=self._settings.orphan_media_age_hours)
        prefixes = build_daily_s3_prefixes(
            self._settings.orphan_scan_lookback_days,
            now=current_utc,
        )

        async with self._advisory_lock.acquire(LOCK_ORPHAN_SCAN) as acquired:
            if not acquired:
                logger.debug("sweeper_orphan_scan_lock_busy")
                return OrphanScanStats(lock_acquired=False)

            objects_checked = 0
            orphans_deleted = 0

            for prefix in prefixes:
                try:
                    objects = await self._s3.list_objects_by_prefix(prefix)
                except Exception as exc:
                    logger.warning(
                        "sweeper_orphan_prefix_list_failed",
                        prefix=prefix,
                        error=str(exc),
                    )
                    continue

                eligible: list[tuple[S3ObjectInfo, uuid.UUID | None]] = []
                for obj in objects:
                    if obj.last_modified > cutoff:
                        continue
                    eligible.append((obj, extract_job_id_from_s3_key(obj.key)))

                if not eligible:
                    continue

                objects_checked += len(eligible)
                candidate_ids = [
                    job_id for _obj, job_id in eligible if job_id is not None
                ]
                existing_ids = await self._fetch_existing_job_ids(candidate_ids)

                for obj, job_id in eligible:
                    if job_id is not None and job_id in existing_ids:
                        continue
                    try:
                        await self._s3.delete_object(obj.key)
                    except Exception as exc:
                        logger.warning(
                            "sweeper_orphan_delete_failed",
                            s3_key=obj.key,
                            error=str(exc),
                        )
                        continue
                    SWEEPER_S3_DELETED_OBJECTS_TOTAL.labels(reason="orphan").inc()
                    orphans_deleted += 1
                    logger.info("sweeper_deleted_orphan_s3_object", s3_key=obj.key)

            return OrphanScanStats(
                lock_acquired=True,
                prefixes_scanned=len(prefixes),
                objects_checked=objects_checked,
                orphans_deleted=orphans_deleted,
            )

    async def _fetch_existing_job_ids(self, job_ids: list[uuid.UUID]) -> set[uuid.UUID]:
        if not job_ids:
            return set()
        found: set[uuid.UUID] = set()
        unique_ids = list(dict.fromkeys(job_ids))
        async with self._session_factory() as session:
            for idx in range(0, len(unique_ids), _DB_EXISTENCE_CHUNK_SIZE):
                chunk = unique_ids[idx : idx + _DB_EXISTENCE_CHUNK_SIZE]
                res = await session.execute(
                    select(Job.id).where(Job.id.in_(chunk)),
                )
                for row_id in res.scalars().all():
                    found.add(row_id)
        return found