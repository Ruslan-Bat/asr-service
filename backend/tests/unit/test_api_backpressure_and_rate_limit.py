"""Unit tests for BackpressureController (semaphore, cache, inflight bytes) and RateLimiter."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.backpressure import BackpressureController
from backend.api.rate_limit import RateLimiter
from backend.shared.config import Settings
from backend.shared.rabbitmq import ASR_JOBS_QUEUE


class _FakeScalarResult:
    def __init__(self, value: int) -> None:
        self._value = value

    def scalar_one(self) -> int:
        return self._value


class _FakeBackpressureSession:
    def __init__(self, queued_bytes: int = 0, fallback_count: int = 0) -> None:
        self.queued_bytes = queued_bytes
        self.fallback_count = fallback_count
        self.calls = 0

    async def execute(self, statement: Any) -> _FakeScalarResult:
        self.calls += 1
        sql_str = str(statement).upper()
        if "COUNT(" in sql_str:
            return _FakeScalarResult(self.fallback_count)
        return _FakeScalarResult(self.queued_bytes)


class _FakeQueueProvider:
    def __init__(self, depth: int = 0, *, fail: bool = False) -> None:
        self.depth = depth
        self.fail = fail
        self.calls = 0

    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int:
        self.calls += 1
        if self.fail:
            raise ConnectionError("RabbitMQ unavailable")
        return self.depth


async def test_upload_slot_rejects_when_concurrency_semaphore_full() -> None:
    settings = Settings(max_concurrent_uploads=1)
    queue = _FakeQueueProvider(depth=0)
    session = _FakeBackpressureSession(queued_bytes=0)
    controller = BackpressureController(settings, queue)

    async with controller.upload_slot(cast(AsyncSession, session)) as tracker:
        tracker.add(500)
        assert controller.inflight_uploads == 1
        assert controller.inflight_bytes == 500

        with pytest.raises(HTTPException) as exc_info:
            async with controller.upload_slot(cast(AsyncSession, session)):
                pass
        assert exc_info.value.status_code == 503
        assert exc_info.value.headers == {"Retry-After": "10"}

    assert controller.inflight_uploads == 0
    assert controller.inflight_bytes == 0


async def test_backpressure_rejects_on_queue_depth_and_queued_plus_inflight_bytes() -> None:
    settings = Settings(
        max_queue_depth=10,
        max_queued_bytes=1000,
        backpressure_cache_ttl_sec=0.0,
    )
    queue = _FakeQueueProvider(depth=10)
    session = _FakeBackpressureSession(queued_bytes=0)
    controller = BackpressureController(settings, queue)

    with pytest.raises(HTTPException) as exc_depth:
        await controller.check_capacity(cast(AsyncSession, session))
    assert exc_depth.value.status_code == 503
    assert exc_depth.value.headers == {"Retry-After": "30"}

    queue.depth = 1
    session.queued_bytes = 600
    async with controller.upload_slot(cast(AsyncSession, session)) as tracker:
        tracker.add(400)
        with pytest.raises(HTTPException) as exc_bytes:
            await controller.check_capacity(cast(AsyncSession, session))
        assert exc_bytes.value.status_code == 503
        assert exc_bytes.value.headers == {"Retry-After": "30"}


async def test_backpressure_cache_hit_below_80_pct_and_bypass_above_80_pct() -> None:
    settings = Settings(
        max_queue_depth=100,
        max_queued_bytes=10_000,
        backpressure_cache_ttl_sec=5.0,
    )
    queue = _FakeQueueProvider(depth=10)
    session = _FakeBackpressureSession(queued_bytes=1000)
    controller = BackpressureController(settings, queue)

    await controller.check_capacity(cast(AsyncSession, session))
    await controller.check_capacity(cast(AsyncSession, session))
    assert queue.calls == 1
    assert session.calls == 1

    # Simulate cached snapshot at 85% of queue depth -> next check bypasses cache.
    controller._cached_queue_depth = 85
    await controller.check_capacity(cast(AsyncSession, session))
    assert queue.calls == 2
    assert session.calls == 2


async def test_backpressure_falls_back_to_db_count_when_rabbitmq_down() -> None:
    settings = Settings(max_queue_depth=5, backpressure_cache_ttl_sec=0.0)
    queue = _FakeQueueProvider(fail=True)
    session = _FakeBackpressureSession(queued_bytes=0, fallback_count=5)
    controller = BackpressureController(settings, queue)

    with pytest.raises(HTTPException) as exc_info:
        await controller.check_capacity(cast(AsyncSession, session))
    assert exc_info.value.status_code == 503


class _FakeRateLimitResult:
    def __init__(self, count: int, expires_at: datetime) -> None:
        self._count = count
        self._expires_at = expires_at

    def one(self) -> tuple[int, datetime]:
        return (self._count, self._expires_at)


class _FakeRateLimitSession:
    def __init__(self, count: int, expires_at: datetime) -> None:
        self.count = count
        self.expires_at = expires_at
        self.commits = 0

    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeRateLimitResult:
        return _FakeRateLimitResult(self.count, self.expires_at)

    async def commit(self) -> None:
        self.commits += 1


async def test_rate_limiter_allows_within_quota_and_raises_429_when_exceeded() -> None:
    settings = Settings(rate_limit_requests=30, rate_limit_window_sec=60)
    limiter = RateLimiter(settings)
    expires = datetime.now(tz=UTC) + timedelta(seconds=25)

    ok_session = _FakeRateLimitSession(count=30, expires_at=expires)
    await limiter.check_and_consume(cast(AsyncSession, ok_session), "user:u1")
    assert ok_session.commits == 1

    over_session = _FakeRateLimitSession(count=31, expires_at=expires)
    with pytest.raises(HTTPException) as exc_info:
        await limiter.check_and_consume(cast(AsyncSession, over_session), "user:u1")
    assert exc_info.value.status_code == 429
    assert exc_info.value.headers is not None
    assert int(exc_info.value.headers["Retry-After"]) >= 1
    assert over_session.commits == 1