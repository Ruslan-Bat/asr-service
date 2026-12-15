"""Unit tests for Sweeper StorageAndPiiCleanupRunner (media, multipart, PII, orphan scan)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.models import Job
from backend.shared.s3 import MultipartUploadInfo, S3ObjectInfo
from backend.sweeper.cleanup import (
    StorageAndPiiCleanupRunner,
    build_daily_s3_prefixes,
)
from backend.sweeper.locks import DedicatedAdvisoryLock
from backend.tests.unit.conftest import pg_dialect


@dataclass
class _CleanupStore:
    jobs: dict[uuid.UUID, Job] = field(default_factory=dict)
    expired_rate_limits_count: int = 4
    xact_lock_acquired: bool = True


class _FakeResult:
    def __init__(self, rows: list[Any], *, rowcount: int | None = None) -> None:
        self._rows = rows
        self.rowcount = len(rows) if rowcount is None else rowcount

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalars(self) -> _FakeResult:
        return self

    def scalar_one(self) -> Any:
        return self._rows[0]


class _FakeCleanupSession:
    def __init__(self, store: _CleanupStore) -> None:
        self._store = store

    async def __aenter__(self) -> _FakeCleanupSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any] | None = None) -> _FakeResult:
        sql_raw = str(statement)
        if "pg_try_advisory_xact_lock" in sql_raw:
            return _FakeResult([self._store.xact_lock_acquired])

        compiled = statement.compile(dialect=pg_dialect())
        sql_norm = " ".join(str(compiled).upper().split())
        set_clause = sql_norm.split(" WHERE ", 1)[0]
        c_params = dict(compiled.params)
        if params:
            c_params.update(params)
        now = datetime.now(tz=UTC)

        # Media retention + deleted jobs selection
        if sql_norm.startswith("SELECT JOBS.ID, JOBS.S3_INPUT_KEY, JOBS.DELETED_AT"):
            hours = int(c_params["hours"])
            cutoff = now - timedelta(hours=hours)
            matches = [
                (job.id, job.s3_input_key, job.deleted_at)
                for job in self._store.jobs.values()
                if job.media_deleted_at is None
                and (
                    job.deleted_at is not None
                    or (
                        job.status in {"completed", "failed"}
                        and job.finished_at is not None
                        and job.finished_at < cutoff
                    )
                )
            ]
            return _FakeResult(matches)

        # Mark media_deleted_at
        if sql_norm.startswith("UPDATE JOBS") and "MEDIA_DELETED_AT" in set_clause:
            job_id = c_params.get("id_1")
            job = self._store.jobs.get(job_id) if isinstance(job_id, uuid.UUID) else None
            if job is not None and job.media_deleted_at is None:
                job.media_deleted_at = now
                job.updated_at = now
            return _FakeResult([])

        # Purge expired transcript PII
        if sql_norm.startswith("UPDATE JOBS") and "TRANSCRIPT_PURGED_AT" in set_clause:
            days = int(c_params["days"])
            cutoff = now - timedelta(days=days)
            purged = 0
            for job in self._store.jobs.values():
                if (
                    job.transcript_purged_at is None
                    and job.result_text is not None
                    and job.status == "completed"
                    and job.finished_at is not None
                    and job.finished_at < cutoff
                ):
                    job.result_text = None
                    job.result_segments = None
                    job.transcript_purged_at = now
                    job.updated_at = now
                    purged += 1
            return _FakeResult([], rowcount=purged)

        # Delete expired rate_limits
        if sql_norm.startswith("DELETE FROM RATE_LIMITS"):
            deleted = self._store.expired_rate_limits_count
            self._store.expired_rate_limits_count = 0
            return _FakeResult([], rowcount=deleted)

        # Orphan scan existence lookup: SELECT jobs.id FROM jobs WHERE jobs.id IN (...)
        if sql_norm.startswith("SELECT JOBS.ID FROM JOBS"):
            requested: set[uuid.UUID] = set()
            for val in c_params.values():
                if isinstance(val, uuid.UUID):
                    requested.add(val)
                elif isinstance(val, (list, tuple, set, frozenset)):
                    for item in val:
                        if isinstance(item, uuid.UUID):
                            requested.add(item)
            existing = [job_id for job_id in requested if job_id in self._store.jobs]
            return _FakeResult(existing)

        return _FakeResult([])


class _FakeSessionFactory:
    def __init__(self, store: _CleanupStore) -> None:
        self._store = store

    def __call__(self) -> _FakeCleanupSession:
        return _FakeCleanupSession(self._store)


class _FakeAdvisoryLock:
    def __init__(self, *, acquired: bool = True) -> None:
        self._acquired = acquired

    @asynccontextmanager
    async def acquire(self, lock_id: int) -> AsyncIterator[bool]:
        yield self._acquired


class _FakeCleanupS3:
    def __init__(
        self,
        *,
        objects_by_prefix: dict[str, list[S3ObjectInfo]] | None = None,
        multiparts: list[MultipartUploadInfo] | None = None,
    ) -> None:
        self.objects_by_prefix = objects_by_prefix or {}
        self.multiparts = multiparts or []
        self.listed_prefixes: list[str] = []
        self.deleted_keys: list[str] = []
        self.aborted_uploads: list[tuple[str, str]] = []

    async def delete_object(self, key: str) -> None:
        self.deleted_keys.append(key)

    async def list_objects_by_prefix(self, prefix: str) -> list[S3ObjectInfo]:
        self.listed_prefixes.append(prefix)
        return list(self.objects_by_prefix.get(prefix, []))

    async def list_multipart_uploads(self, prefix: str = "raw/") -> list[MultipartUploadInfo]:
        return list(self.multiparts)

    async def abort_multipart_upload(self, *, key: str, upload_id: str) -> None:
        self.aborted_uploads.append((key, upload_id))


def _make_job(
    *,
    status: str = "completed",
    finished_ago_hours: int | None = None,
    deleted: bool = False,
    result_text: str | None = "Transcript text",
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
        file_size_bytes=100,
        s3_input_key=f"raw/2026/12/13/{job_id}/source",
        media_deleted_at=None,
        deleted_at=now if deleted else None,
        transcript_purged_at=None,
        language="en",
        options_json={},
        result_text=result_text,
        result_segments=[{"id": 0, "start": 0.0, "end": 1.0, "text": "Hi"}]
        if result_text
        else None,
        publish_seq=1,
        retry_count=0,
        lease_recoveries=0,
        republish_count=0,
        delivery_attempts=1,
        created_at=now,
        finished_at=(
            now - timedelta(hours=finished_ago_hours)
            if finished_ago_hours is not None
            else None
        ),
        updated_at=now,
    )


def test_build_daily_s3_prefixes_exact_date_bounded_window() -> None:
    anchor = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
    prefixes = build_daily_s3_prefixes(3, now=anchor)
    assert prefixes == [
        "raw/2026/12/13/",
        "raw/2026/12/12/",
        "raw/2026/12/11/",
    ]


async def test_cleanup_cycle_deletes_media_aborts_stale_multiparts_and_purges_pii() -> None:
    now = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
    old_completed = _make_job(status="completed", finished_ago_hours=24 * 35)  # >48h & >30d
    soft_deleted = _make_job(status="queued", deleted=True)
    recent_completed = _make_job(status="completed", finished_ago_hours=2)

    store = _CleanupStore(
        jobs={
            old_completed.id: old_completed,
            soft_deleted.id: soft_deleted,
            recent_completed.id: recent_completed,
        },
        expired_rate_limits_count=5,
    )
    s3 = _FakeCleanupS3(
        multiparts=[
            MultipartUploadInfo(
                key="raw/2026/12/10/old/source",
                upload_id="up-old",
                initiated=now - timedelta(hours=30),
            ),
            MultipartUploadInfo(
                key="raw/2026/12/13/fresh/source",
                upload_id="up-fresh",
                initiated=now - timedelta(hours=2),
            ),
            MultipartUploadInfo(
                key="raw/2026/12/13/no-ts/source",
                upload_id="up-no-ts",
                initiated=None,
            ),
        ],
    )
    settings = Settings(
        media_retention_hours=48,
        multipart_abort_age_hours=24,
        transcript_retention_days=30,
    )
    runner = StorageAndPiiCleanupRunner(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=s3,
        advisory_lock=cast(DedicatedAdvisoryLock, _FakeAdvisoryLock(acquired=True)),
    )

    stats = await runner.run_cleanup_cycle(now=now)
    assert stats.media_deleted == 2
    assert stats.multiparts_aborted == 1
    assert stats.rate_limits_deleted == 5
    assert stats.transcripts_purged == 1

    assert set(s3.deleted_keys) == {old_completed.s3_input_key, soft_deleted.s3_input_key}
    assert s3.aborted_uploads == [("raw/2026/12/10/old/source", "up-old")]

    assert old_completed.media_deleted_at is not None
    assert old_completed.result_text is None
    assert old_completed.result_segments is None
    assert old_completed.transcript_purged_at is not None

    assert soft_deleted.media_deleted_at is not None
    assert recent_completed.media_deleted_at is None
    assert recent_completed.result_text == "Transcript text"


async def test_cleanup_cycle_skips_transcript_purge_when_retention_days_is_zero() -> None:
    very_old = _make_job(status="completed", finished_ago_hours=24 * 365)
    store = _CleanupStore(jobs={very_old.id: very_old}, expired_rate_limits_count=0)
    runner = StorageAndPiiCleanupRunner(
        settings=Settings(transcript_retention_days=0, media_retention_hours=48),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=_FakeCleanupS3(),
        advisory_lock=cast(DedicatedAdvisoryLock, _FakeAdvisoryLock(acquired=True)),
    )

    stats = await runner.run_cleanup_cycle()
    assert stats.transcripts_purged == 0
    assert very_old.result_text == "Transcript text"
    assert very_old.transcript_purged_at is None


async def test_orphan_scan_is_date_bounded_respects_age_and_preserves_db_jobs() -> None:
    now = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
    existing_job = _make_job(status="completed")
    orphan_job_id = uuid.uuid4()
    too_fresh_orphan_id = uuid.uuid4()
    out_of_window_id = uuid.uuid4()

    existing_key = f"raw/2026/12/12/{existing_job.id}/source"
    orphan_key = f"raw/2026/12/12/{orphan_job_id}/source"
    fresh_orphan_key = f"raw/2026/12/13/{too_fresh_orphan_id}/source"
    out_of_window_key = f"raw/2026/11/01/{out_of_window_id}/source"

    s3 = _FakeCleanupS3(
        objects_by_prefix={
            "raw/2026/12/13/": [
                S3ObjectInfo(
                    key=fresh_orphan_key,
                    last_modified=now - timedelta(hours=3),  # Younger than 24h -> keep
                    size=100,
                ),
            ],
            "raw/2026/12/12/": [
                S3ObjectInfo(
                    key=existing_key,
                    last_modified=now - timedelta(hours=30),  # Exists in DB -> keep
                    size=100,
                ),
                S3ObjectInfo(
                    key=orphan_key,
                    last_modified=now - timedelta(hours=30),  # Missing from DB & >24h -> delete
                    size=100,
                ),
            ],
            "raw/2026/11/01/": [
                S3ObjectInfo(
                    key=out_of_window_key,
                    last_modified=now - timedelta(days=40),  # Outside lookback -> never listed
                    size=100,
                ),
            ],
        },
    )
    store = _CleanupStore(jobs={existing_job.id: existing_job})
    runner = StorageAndPiiCleanupRunner(
        settings=Settings(orphan_media_age_hours=24, orphan_scan_lookback_days=2),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        s3_storage=s3,
        advisory_lock=cast(DedicatedAdvisoryLock, _FakeAdvisoryLock(acquired=True)),
    )

    stats = await runner.run_orphan_scan_once(now=now)
    assert stats.lock_acquired is True
    assert stats.prefixes_scanned == 2
    assert stats.objects_checked == 2
    assert stats.orphans_deleted == 1
    assert s3.listed_prefixes == ["raw/2026/12/13/", "raw/2026/12/12/"]
    assert s3.deleted_keys == [orphan_key]