"""Upload concurrency semaphore, in-flight byte accounting, and queue/storage backpressure."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.metrics import (
    BACKPRESSURE_REJECTIONS_TOTAL,
    INFLIGHT_UPLOAD_BYTES,
    INFLIGHT_UPLOADS,
)
from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import Job
from backend.shared.rabbitmq import ASR_JOBS_QUEUE

logger = get_logger(__name__)

_CACHE_BYPASS_THRESHOLD_RATIO = 0.80
_ACTIVE_STATUSES = ("pending", "queued", "processing")


class QueueDepthProvider(Protocol):
    """Minimal protocol for querying RabbitMQ queue depth."""

    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int: ...


class InflightByteTracker:
    """Tracks bytes streamed by a single upload and guarantees rollback on completion/error."""

    def __init__(self, controller: BackpressureController) -> None:
        self._controller = controller
        self._recorded_bytes = 0

    def add(self, num_bytes: int) -> None:
        """Record newly received bytes for this upload."""
        if num_bytes <= 0:
            return
        self._recorded_bytes += num_bytes
        self._controller._add_inflight_bytes(num_bytes)

    def release(self) -> None:
        """Subtract all bytes recorded by this upload from the replica-wide counter."""
        if self._recorded_bytes > 0:
            self._controller._add_inflight_bytes(-self._recorded_bytes)
            self._recorded_bytes = 0


class BackpressureController:
    """Guards API capacity with concurrency semaphore, RabbitMQ depth, and queued+inflight bytes."""

    def __init__(
        self,
        settings: Settings,
        queue_provider: QueueDepthProvider,
    ) -> None:
        self._settings = settings
        self._queue_provider = queue_provider
        self._semaphore = asyncio.Semaphore(settings.max_concurrent_uploads)
        self._cache_lock = asyncio.Lock()

        self._inflight_uploads = 0
        self._inflight_bytes = 0

        self._cached_queue_depth: int | None = None
        self._cached_queued_bytes: int | None = None
        self._cache_updated_monotonic: float | None = None

    @property
    def inflight_uploads(self) -> int:
        """Current count of concurrent uploads holding semaphore slots."""
        return self._inflight_uploads

    @property
    def inflight_bytes(self) -> int:
        """Current total in-flight upload bytes on this API replica."""
        return self._inflight_bytes

    def _add_inflight_bytes(self, delta: int) -> None:
        self._inflight_bytes = max(0, self._inflight_bytes + delta)
        INFLIGHT_UPLOAD_BYTES.set(self._inflight_bytes)

    def _is_cache_usable(self, now: float) -> bool:
        if (
            self._cache_updated_monotonic is None
            or self._cached_queue_depth is None
            or self._cached_queued_bytes is None
        ):
            return False

        if self._settings.backpressure_cache_ttl_sec <= 0:
            return False

        if (now - self._cache_updated_monotonic) >= self._settings.backpressure_cache_ttl_sec:
            return False

        depth_high = (
            self._cached_queue_depth
            >= self._settings.max_queue_depth * _CACHE_BYPASS_THRESHOLD_RATIO
        )
        bytes_high = (
            self._cached_queued_bytes + self._inflight_bytes
            >= self._settings.max_queued_bytes * _CACHE_BYPASS_THRESHOLD_RATIO
        )
        return not (depth_high or bytes_high)

    async def _query_queued_bytes(self, session: AsyncSession) -> int:
        result = await session.execute(
            select(func.coalesce(func.sum(Job.file_size_bytes), 0)).where(
                Job.deleted_at.is_(None),
                Job.status.in_(_ACTIVE_STATUSES),
            ),
        )
        return int(result.scalar_one())

    async def _get_backpressure_snapshot(self, session: AsyncSession) -> tuple[int, int]:
        now = time.monotonic()
        if self._is_cache_usable(now):
            assert self._cached_queue_depth is not None
            assert self._cached_queued_bytes is not None
            return self._cached_queue_depth, self._cached_queued_bytes

        async with self._cache_lock:
            now = time.monotonic()
            if self._is_cache_usable(now):
                assert self._cached_queue_depth is not None
                assert self._cached_queued_bytes is not None
                return self._cached_queue_depth, self._cached_queued_bytes

            queued_bytes = await self._query_queued_bytes(session)
            try:
                queue_depth = await self._queue_provider.get_queue_depth(ASR_JOBS_QUEUE)
            except Exception as exc:
                # RabbitMQ outage should not block accepting jobs into DB as 'pending';
                # fall back to active DB job count for queue depth protection.
                logger.warning("backpressure_rabbitmq_depth_fallback", error=str(exc))
                count_result = await session.execute(
                    select(func.count(Job.id)).where(
                        Job.deleted_at.is_(None),
                        Job.status.in_(("pending", "queued")),
                    ),
                )
                queue_depth = int(count_result.scalar_one())

            self._cached_queue_depth = queue_depth
            self._cached_queued_bytes = queued_bytes
            self._cache_updated_monotonic = time.monotonic()
            return queue_depth, queued_bytes

    async def check_capacity(self, session: AsyncSession) -> None:
        """Verify queue depth and total queued + in-flight bytes are below configured limits."""
        queue_depth, queued_bytes = await self._get_backpressure_snapshot(session)
        if queue_depth >= self._settings.max_queue_depth:
            BACKPRESSURE_REJECTIONS_TOTAL.labels(reason="queue_depth").inc()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Processing queue is at capacity; retry later",
                headers={"Retry-After": "30"},
            )

        total_bytes = queued_bytes + self._inflight_bytes
        if total_bytes >= self._settings.max_queued_bytes:
            BACKPRESSURE_REJECTIONS_TOTAL.labels(reason="queued_bytes").inc()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Queued media storage budget reached; retry later",
                headers={"Retry-After": "30"},
            )

    @asynccontextmanager
    async def upload_slot(self, session: AsyncSession) -> AsyncIterator[InflightByteTracker]:
        """Acquire concurrency semaphore and verify backpressure before streaming."""
        if self._semaphore.locked():
            BACKPRESSURE_REJECTIONS_TOTAL.labels(reason="concurrent_uploads").inc()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Too many concurrent uploads on this replica",
                headers={"Retry-After": "10"},
            )

        await self._semaphore.acquire()
        self._inflight_uploads += 1
        INFLIGHT_UPLOADS.set(self._inflight_uploads)
        tracker = InflightByteTracker(self)
        try:
            await self.check_capacity(session)
            yield tracker
        finally:
            tracker.release()
            self._inflight_uploads = max(0, self._inflight_uploads - 1)
            INFLIGHT_UPLOADS.set(self._inflight_uploads)
            self._semaphore.release()