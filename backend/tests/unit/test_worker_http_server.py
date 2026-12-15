"""Unit tests for worker internal Starlette /health/live, /health/ready, and /metrics (:8001)."""

from __future__ import annotations

import httpx

from backend.shared.config import Settings
from backend.worker.engine import MockASREngine
from backend.worker.http_server import create_worker_http_app


async def test_worker_health_and_metrics_endpoints() -> None:
    engine = MockASREngine(Settings(asr_engine="mock"))

    async def ok_check() -> bool:
        return True

    async def fail_check() -> bool:
        return False

    # Before model.load() -> /health/ready returns 503 with model='loading'.
    app_loading = create_worker_http_app(
        engine=engine,
        db_health_fn=ok_check,
        s3_health_fn=ok_check,
        rmq_health_fn=ok_check,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_loading),
        base_url="http://test",
    ) as client:
        live = await client.get("/health/live")
        assert live.status_code == 200

        ready_loading = await client.get("/health/ready")
        assert ready_loading.status_code == 503
        assert ready_loading.json()["checks"]["model"] == "loading"

    # After model.load() -> 200 when all deps ok; 503 if any dep fails.
    engine.load()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_loading),
        base_url="http://test",
    ) as client:
        ready_ok = await client.get("/health/ready")
        assert ready_ok.status_code == 200
        assert ready_ok.json() == {
            "status": "ok",
            "checks": {"model": "ok", "postgres": "ok", "s3": "ok", "rabbitmq": "ok"},
        }

        metrics_resp = await client.get("/metrics")
        assert metrics_resp.status_code == 200
        assert "asr_jobs_processed_total" in metrics_resp.text
        assert "asr_inference_duration_seconds" in metrics_resp.text
        assert "asr_lease_lost_total" in metrics_resp.text
        assert "asr_oom_restarts_total" in metrics_resp.text
        assert "asr_dependency_outage_pauses_total" in metrics_resp.text

    app_degraded = create_worker_http_app(
        engine=engine,
        db_health_fn=ok_check,
        s3_health_fn=fail_check,
        rmq_health_fn=ok_check,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_degraded),
        base_url="http://test",
    ) as client:
        ready_bad = await client.get("/health/ready")
        assert ready_bad.status_code == 503
        assert ready_bad.json()["checks"]["s3"] == "error"