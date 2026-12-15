"""Async SQLAlchemy engine and session factory helpers."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from backend.shared.config import Settings


def create_engine_from_settings(
    settings: Settings,
    *,
    use_null_pool: bool = False,
) -> AsyncEngine:
    """Create an AsyncEngine with either pooled connections or NullPool."""
    if use_null_pool:
        return create_async_engine(
            settings.database_url,
            poolclass=NullPool,
            pool_pre_ping=True,
        )
    return create_async_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_pre_ping=True,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create an async session factory with expire_on_commit disabled."""
    return async_sessionmaker(
        bind=engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
    )