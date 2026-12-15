"""PostgreSQL-backed atomic fixed-window rate limiter."""

from __future__ import annotations

import math
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.metrics import RATE_LIMIT_REJECTIONS_TOTAL
from backend.shared.config import Settings

_RATE_LIMIT_UPSERT_SQL = text(
    """
    INSERT INTO rate_limits (key, count, expires_at)
    VALUES (:key, 1, NOW() + make_interval(secs => :window_sec))
    ON CONFLICT (key) DO UPDATE
    SET
        count = CASE
            WHEN rate_limits.expires_at <= NOW() THEN 1
            ELSE rate_limits.count + 1
        END,
        expires_at = CASE
            WHEN rate_limits.expires_at <= NOW() THEN EXCLUDED.expires_at
            ELSE rate_limits.expires_at
        END
    RETURNING count, expires_at
    """,
)


class RateLimiter:
    """Enforces per-user request quotas via atomic PostgreSQL upserts."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def check_and_consume(self, session: AsyncSession, key: str) -> None:
        """Increment counter for key and raise HTTP 429 if limit is exceeded."""
        result = await session.execute(
            _RATE_LIMIT_UPSERT_SQL,
            {
                "key": key,
                "window_sec": self._settings.rate_limit_window_sec,
            },
        )
        row = result.one()
        count = int(row[0])
        expires_at: datetime = row[1]
        await session.commit()

        if count > self._settings.rate_limit_requests:
            RATE_LIMIT_REJECTIONS_TOTAL.inc()
            now = datetime.now(tz=UTC)
            exp_utc = (
                expires_at.replace(tzinfo=UTC)
                if expires_at.tzinfo is None
                else expires_at.astimezone(UTC)
            )
            retry_after = max(1, math.ceil((exp_utc - now).total_seconds()))
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
                headers={"Retry-After": str(retry_after)},
            )