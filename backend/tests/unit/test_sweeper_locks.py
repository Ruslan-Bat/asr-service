"""Unit tests for safe PostgreSQL advisory locks without connection-pool leaks."""

from __future__ import annotations

from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from backend.sweeper.locks import (
    LOCK_JOB_RECOVERY,
    DedicatedAdvisoryLock,
    try_advisory_xact_lock,
)


class _ScalarResult:
    def __init__(self, value: bool) -> None:
        self._value = value

    def scalar_one(self) -> bool:
        return self._value


class _FakeDedicatedConn:
    def __init__(self, *, acquire_result: bool = True, fail_unlock: bool = False) -> None:
        self._acquire_result = acquire_result
        self._fail_unlock = fail_unlock
        self.isolation_levels: list[str] = []
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.closed = False

    async def execution_options(self, *, isolation_level: str) -> _FakeDedicatedConn:
        self.isolation_levels.append(isolation_level)
        return self

    async def execute(self, statement: Any, params: dict[str, Any]) -> _ScalarResult:
        sql = str(statement)
        self.executed.append((sql, params))
        if "pg_advisory_unlock" in sql:
            if self._fail_unlock:
                raise ConnectionError("lost connection during unlock")
            return _ScalarResult(True)
        return _ScalarResult(self._acquire_result)

    async def close(self) -> None:
        self.closed = True


class _FakeNullPoolEngine:
    def __init__(self, conn: _FakeDedicatedConn) -> None:
        self._conn = conn
        self.connect_calls = 0

    async def connect(self) -> _FakeDedicatedConn:
        self.connect_calls += 1
        return self._conn


async def test_dedicated_advisory_lock_acquires_unlocks_and_closes_on_success() -> None:
    conn = _FakeDedicatedConn(acquire_result=True)
    engine = _FakeNullPoolEngine(conn)
    lock = DedicatedAdvisoryLock(cast(AsyncEngine, engine))

    async with lock.acquire(LOCK_JOB_RECOVERY) as acquired:
        assert acquired is True
        assert conn.closed is False

    assert engine.connect_calls == 1
    assert conn.isolation_levels == ["AUTOCOMMIT"]
    assert len(conn.executed) == 2
    assert "pg_try_advisory_lock" in conn.executed[0][0]
    assert conn.executed[0][1] == {"lock_id": LOCK_JOB_RECOVERY}
    assert "pg_advisory_unlock" in conn.executed[1][0]
    assert conn.executed[1][1] == {"lock_id": LOCK_JOB_RECOVERY}
    assert conn.closed is True


async def test_dedicated_advisory_lock_unlocks_and_closes_even_on_exception() -> None:
    conn = _FakeDedicatedConn(acquire_result=True)
    engine = _FakeNullPoolEngine(conn)
    lock = DedicatedAdvisoryLock(cast(AsyncEngine, engine))

    with pytest.raises(RuntimeError, match="boom"):
        async with lock.acquire(LOCK_JOB_RECOVERY) as acquired:
            assert acquired is True
            raise RuntimeError("boom")

    assert len(conn.executed) == 2
    assert "pg_advisory_unlock" in conn.executed[1][0]
    assert conn.closed is True


async def test_dedicated_advisory_lock_skips_unlock_when_busy_and_still_closes() -> None:
    conn = _FakeDedicatedConn(acquire_result=False)
    engine = _FakeNullPoolEngine(conn)
    lock = DedicatedAdvisoryLock(cast(AsyncEngine, engine))

    async with lock.acquire(LOCK_JOB_RECOVERY) as acquired:
        assert acquired is False

    assert len(conn.executed) == 1
    assert "pg_try_advisory_lock" in conn.executed[0][0]
    assert conn.closed is True


async def test_dedicated_advisory_lock_closes_connection_even_if_unlock_fails() -> None:
    conn = _FakeDedicatedConn(acquire_result=True, fail_unlock=True)
    engine = _FakeNullPoolEngine(conn)
    lock = DedicatedAdvisoryLock(cast(AsyncEngine, engine))

    async with lock.acquire(LOCK_JOB_RECOVERY) as acquired:
        assert acquired is True

    assert conn.closed is True


async def test_try_advisory_xact_lock_executes_xact_lock_sql() -> None:
    class _FakeXactSession:
        def __init__(self, result: bool) -> None:
            self._result = result
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def execute(self, statement: Any, params: dict[str, Any]) -> _ScalarResult:
            self.calls.append((str(statement), params))
            return _ScalarResult(self._result)

    sess_ok = _FakeXactSession(True)
    assert await try_advisory_xact_lock(cast(AsyncSession, sess_ok), 42) is True
    assert "pg_try_advisory_xact_lock" in sess_ok.calls[0][0]
    assert sess_ok.calls[0][1] == {"lock_id": 42}

    sess_busy = _FakeXactSession(False)
    assert await try_advisory_xact_lock(cast(AsyncSession, sess_busy), 42) is False