"""FastAPI application factory, lifecycle management, and HTTP metrics middleware."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware

from backend.api.auth import JWKSValidator
from backend.api.backpressure import BackpressureController
from backend.api.metrics import HTTP_REQUESTS_TOTAL
from backend.api.rate_limit import RateLimiter
from backend.api.routes.api_keys import router as api_keys_router
from backend.api.routes.health import router as health_router
from backend.api.routes.transcriptions import router as transcriptions_router
from backend.shared.config import Settings, get_settings
from backend.shared.db import create_engine_from_settings, create_session_factory
from backend.shared.logging import configure_logging, get_logger
from backend.shared.rabbitmq import RabbitMQClient
from backend.shared.s3 import S3Storage

logger = get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build and configure the FastAPI application instance."""
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging("api", resolved_settings.log_level)
        engine = create_engine_from_settings(resolved_settings)
        session_factory = create_session_factory(engine)
        s3_storage = S3Storage(resolved_settings)
        rabbitmq_client = RabbitMQClient(resolved_settings)
        jwks_validator = JWKSValidator(resolved_settings)
        backpressure = BackpressureController(resolved_settings, rabbitmq_client)
        rate_limiter = RateLimiter(resolved_settings)

        try:
            await rabbitmq_client.connect()
        except Exception as exc:
            # Allow startup during transient RabbitMQ unavailability; jobs can land in 'pending'.
            logger.warning("api_startup_rabbitmq_unavailable", error=str(exc))

        app.state.settings = resolved_settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.s3_storage = s3_storage
        app.state.rabbitmq_client = rabbitmq_client
        app.state.jwks_validator = jwks_validator
        app.state.backpressure = backpressure
        app.state.rate_limiter = rate_limiter

        try:
            yield
        finally:
            await jwks_validator.close()
            await rabbitmq_client.close()
            await engine.dispose()

    app = FastAPI(
        title="ASR Service API",
        version="0.1.0",
        lifespan=lifespan,
    )

    cors_origins = resolved_settings.cors_origins_list
    allow_wildcard = "*" in cors_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=not allow_wildcard,
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-API-Key"],
        expose_headers=["Content-Disposition", "Retry-After"],
    )

    @app.middleware("http")
    async def record_http_metrics(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
            return response
        finally:
            route_obj = request.scope.get("route")
            route_path = str(getattr(route_obj, "path", "unmatched"))
            HTTP_REQUESTS_TOTAL.labels(
                method=request.method,
                route=route_path,
                status=str(status_code),
            ).inc()

    app.include_router(health_router)
    app.include_router(api_keys_router)
    app.include_router(transcriptions_router)

    return app


app = create_app()