"""Internal liveness, readiness, and Prometheus metrics routes (blocked externally by Nginx)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.dependencies import get_db_session, get_rabbitmq_client, get_s3_storage
from backend.shared.rabbitmq import RabbitMQClient
from backend.shared.s3 import S3Storage

router = APIRouter(tags=["observability"])


@router.get("/health/live")
async def health_live() -> dict[str, str]:
    """Liveness probe indicating the API process event loop is responsive."""
    return {"status": "ok"}


@router.get("/health/ready")
async def health_ready(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    s3_storage: Annotated[S3Storage, Depends(get_s3_storage)],
    rabbitmq_client: Annotated[RabbitMQClient, Depends(get_rabbitmq_client)],
) -> JSONResponse:
    """Readiness probe verifying PostgreSQL, SeaweedFS S3 bucket, and RabbitMQ."""
    checks: dict[str, str] = {}

    try:
        await session.execute(text("SELECT 1"))
        checks["postgres"] = "ok"
    except Exception:
        checks["postgres"] = "error"

    try:
        await s3_storage.head_bucket()
        checks["s3"] = "ok"
    except Exception:
        checks["s3"] = "error"

    try:
        rmq_ok = await rabbitmq_client.check_health()
        checks["rabbitmq"] = "ok" if rmq_ok else "error"
    except Exception:
        checks["rabbitmq"] = "error"

    all_ok = all(value == "ok" for value in checks.values())
    return JSONResponse(
        status_code=status.HTTP_200_OK if all_ok else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ok" if all_ok else "degraded",
            "checks": checks,
        },
    )


@router.get("/metrics")
async def metrics() -> Response:
    """Expose Prometheus scrape endpoint for the API process."""
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)