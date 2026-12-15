"""Unit tests for /health/live, /health/ready, and Prometheus /metrics endpoints."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import httpx
from fastapi import FastAPI

from backend.api.dependencies import get_db_session, get_rabbitmq_client, get_s3_storage
from backend.api.main import create_app
from backend.api.routes.health import router as health_router
from backend.shared.config import Settings


class _FakeHealthSession:
    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    async def execute(self, statement: Any) -> int:
        if self._fail:
            raise ConnectionError("PostgreSQL unreachable")
        return 1


class _FakeHealthS3:
    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail

    async def head_bucket(self) -> None:
        if self._fail:
            raise RuntimeError("SeaweedFS unreachable")


class _FakeHealthRabbitMQ:
    def __init__(self, *, healthy: bool = True) -> None:
        self._healthy = healthy

    async def check_health(self) -> bool:
        return self._healthy


def _build_health_app(
    *,
    db_fail: bool = False,
    s3_fail: bool = False,
    rmq_healthy: bool = True,
) -> FastAPI:
    app = FastAPI()
    app.include_router(health_router)

    async def _override_session() -> AsyncIterator[_FakeHealthSession]:
        yield _FakeHealthSession(fail=db_fail)

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_s3_storage] = lambda: _FakeHealthS3(fail=s3_fail)
    app.dependency_overrides[get_rabbitmq_client] = lambda: _FakeHealthRabbitMQ(
        healthy=rmq_healthy,
    )
    return app


async def test_health_live_returns_200() -> None:
    app = _build_health_app()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/health/live")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


async def test_health_ready_returns_200_when_all_dependencies_healthy() -> None:
    app = _build_health_app(db_fail=False, s3_fail=False, rmq_healthy=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/health/ready")
    assert resp.status_code == 200
    assert resp.json() == {
        "status": "ok",
        "checks": {"postgres": "ok", "s3": "ok", "rabbitmq": "ok"},
    }


async def test_health_ready_returns_503_when_any_dependency_fails() -> None:
    for flags, failed_key in (
        ({"db_fail": True}, "postgres"),
        ({"s3_fail": True}, "s3"),
        ({"rmq_healthy": False}, "rabbitmq"),
    ):
        app = _build_health_app(**flags)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        ) as client:
            resp = await client.get("/health/ready")
        assert resp.status_code == 503
        body = resp.json()
        assert body["status"] == "degraded"
        assert body["checks"][failed_key] == "error"


async def test_metrics_endpoint_exposes_prometheus_metrics_and_records_http_requests() -> None:
    app = create_app(Settings())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        live_resp = await client.get("/health/live")
        assert live_resp.status_code == 200

        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "text/plain" in metrics_resp.headers["content-type"]
        body = metrics_resp.text
        assert "asr_http_requests_total" in body
        assert 'route="/health/live"' in body
        assert "asr_upload_bytes_total" in body
        assert "asr_inflight_uploads" in body
        assert "asr_inflight_upload_bytes" in body