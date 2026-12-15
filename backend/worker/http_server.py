"""Internal Starlette HTTP server for worker /health/live, /health/ready, and /metrics (:8001)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from backend.worker.engine import ASREngine


def create_worker_http_app(
    *,
    engine: ASREngine,
    db_health_fn: Callable[[], Awaitable[bool]],
    s3_health_fn: Callable[[], Awaitable[bool]],
    rmq_health_fn: Callable[[], Awaitable[bool]],
) -> Starlette:
    """Create internal observability app bound to worker health probes and Prometheus metrics."""

    async def health_live(_request: Request) -> JSONResponse:
        return JSONResponse({"status": "ok"})

    async def health_ready(_request: Request) -> JSONResponse:
        checks = {
            "model": "ok" if engine.is_loaded else "loading",
            "postgres": "ok" if await db_health_fn() else "error",
            "s3": "ok" if await s3_health_fn() else "error",
            "rabbitmq": "ok" if await rmq_health_fn() else "error",
        }
        all_ok = all(value == "ok" for value in checks.values())
        return JSONResponse(
            status_code=200 if all_ok else 503,
            content={"status": "ok" if all_ok else "degraded", "checks": checks},
        )

    async def metrics(_request: Request) -> Response:
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return Starlette(
        routes=[
            Route("/health/live", health_live, methods=["GET"]),
            Route("/health/ready", health_ready, methods=["GET"]),
            Route("/metrics", metrics, methods=["GET"]),
        ],
    )