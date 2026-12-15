"""FastAPI dependency providers for DB sessions, auth, storage, broker, and guards."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import AuthenticatedPrincipal, JWKSValidator, authenticate_api_key
from backend.api.backpressure import BackpressureController
from backend.api.rate_limit import RateLimiter
from backend.shared.config import Settings
from backend.shared.rabbitmq import RabbitMQClient
from backend.shared.s3 import S3Storage


def get_app_settings(request: Request) -> Settings:
    """Return Settings bound to FastAPI app state."""
    settings: Settings = request.app.state.settings
    return settings


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Yield an AsyncSession per request."""
    session_factory = request.app.state.session_factory
    async with session_factory() as session:
        yield session


def get_s3_storage(request: Request) -> S3Storage:
    """Return S3Storage bound to FastAPI app state."""
    storage: S3Storage = request.app.state.s3_storage
    return storage


def get_rabbitmq_client(request: Request) -> RabbitMQClient:
    """Return RabbitMQClient bound to FastAPI app state."""
    client: RabbitMQClient = request.app.state.rabbitmq_client
    return client


def get_jwks_validator(request: Request) -> JWKSValidator:
    """Return JWKSValidator bound to FastAPI app state."""
    validator: JWKSValidator = request.app.state.jwks_validator
    return validator


def get_backpressure_controller(request: Request) -> BackpressureController:
    """Return BackpressureController bound to FastAPI app state."""
    controller: BackpressureController = request.app.state.backpressure
    return controller


def get_rate_limiter(request: Request) -> RateLimiter:
    """Return RateLimiter bound to FastAPI app state."""
    limiter: RateLimiter = request.app.state.rate_limiter
    return limiter


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Authorization header format; expected Bearer token",
        )
    token_value = parts[1].strip()
    if not token_value:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty Bearer token",
        )
    return token_value


async def require_jwt_user(
    jwks_validator: Annotated[JWKSValidator, Depends(get_jwks_validator)],
    authorization: Annotated[str | None, Header()] = None,
) -> AuthenticatedPrincipal:
    """Require a valid Keycloak JWT Bearer token (strictly disallows X-API-Key)."""
    bearer = _extract_bearer_token(authorization)
    if bearer is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer JWT authorization header",
        )
    return await jwks_validator.verify_token(bearer)


async def require_authenticated_user(
    session: Annotated[AsyncSession, Depends(get_db_session)],
    jwks_validator: Annotated[JWKSValidator, Depends(get_jwks_validator)],
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
) -> AuthenticatedPrincipal:
    """Authenticate caller using either Keycloak JWT Bearer token or X-API-Key."""
    if authorization is not None:
        bearer = _extract_bearer_token(authorization)
        assert bearer is not None
        return await jwks_validator.verify_token(bearer)

    if x_api_key is not None:
        return await authenticate_api_key(x_api_key, session)

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Missing authentication credentials (Bearer JWT or X-API-Key)",
    )