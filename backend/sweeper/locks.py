"""Safe PostgreSQL advisory locks without connection-pool leaks."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from backend.shared.logging import get_logger

logger = get_logger(__name__)

# Deterministic 64-bit signed PostgreSQL advisory lock keys per Sweeper contour.
LOCK_JOB_RECOVERY = 710_001
LOCK_STORAGE_CLEANUP = 710_002
LOCK_ORPHAN_SCAN = 710_003
LOCK_DB_HOUSEKEEPING = 710_004


async def try_advisory_xact_lock(session: AsyncSession, lock_id: int) -> bool:
    """Acquire a transaction-scoped advisory lock (automatically released on commit/rollback)."""
    result = await session.execute(
        text("SELECT pg_try_advisory_xact_lock(:lock_id)"),
        {"lock_id": lock_id},
    )
    return bool(result.scalar_one())


class DedicatedAdvisoryLock:
    """Session-scoped advisory lock held on a dedicated NullPool autocommit connection."""

    def __init__(self, null_pool_engine: AsyncEngine) -> None:
        self._engine = null_pool_engine

    @asynccontextmanager
    async def acquire(self, lock_id: int) -> AsyncIterator[bool]:
        """Acquire pg_try_advisory_lock on a non-pooled connection and always unlock/close."""
        raw_conn = await self._engine.connect()
        conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
        acquired = False
        try:
            res = await conn.execute(
                text("SELECT pg_try_advisory_lock(:lock_id)"),
                {"lock_id": lock_id},
            )
            acquired = bool(res.scalar_one())
            yield acquired
        finally:
            if acquired:
                try:
                    await conn.execute(
                        text("SELECT pg_advisory_unlock(:lock_id)"),
                        {"lock_id": lock_id},
                    )
                except Exception as unlock_exc:
                    logger.warning(
                        "advisory_unlock_failed",
                        lock_id=lock_id,
                        error=str(unlock_exc),
                    )
            await conn.close()