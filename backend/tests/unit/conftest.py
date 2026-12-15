"""Shared helpers for unit tests."""

from __future__ import annotations

from typing import Any

from sqlalchemy.dialects import postgresql


def pg_dialect() -> Any:
    """Return a PostgreSQL SQLAlchemy dialect instance for SQL compilation in tests."""
    return postgresql.dialect()  # type: ignore[no-untyped-call]