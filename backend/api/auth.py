"""Authentication: Keycloak RS256 JWKS (with anti-DoS cooldown) and X-API-Key."""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import jwt
from fastapi import HTTPException, status
from jwt.algorithms import RSAAlgorithm
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import ApiKey
from backend.shared.security import hash_api_key

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class AuthenticatedPrincipal:
    """Resolved caller identity from either Keycloak JWT or X-API-Key."""

    user_id: str
    auth_type: Literal["jwt", "api_key"]
    api_key_id: uuid.UUID | None = None


class JWKSValidator:
    """Validates Keycloak RS256 JWTs with cached JWKS and anti-DoS refresh cooldown."""

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._owns_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(timeout=5.0)
        self._lock = asyncio.Lock()
        self._keys_by_kid: dict[str, Any] = {}
        self._last_refresh_monotonic: float | None = None

    async def close(self) -> None:
        """Close the internally owned HTTP client if applicable."""
        if self._owns_client:
            await self._http_client.aclose()

    def _can_refresh_now(self, now: float) -> bool:
        if self._last_refresh_monotonic is None:
            return True
        elapsed = now - self._last_refresh_monotonic
        return elapsed >= self._settings.jwks_refresh_min_interval_sec

    async def _fetch_jwks(self) -> dict[str, Any]:
        response = await self._http_client.get(self._settings.keycloak_jwks_url)
        response.raise_for_status()
        payload = response.json()
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list):
            msg = "Invalid JWKS payload: missing 'keys' list"
            raise ValueError(msg)

        parsed: dict[str, Any] = {}
        for jwk in raw_keys:
            if not isinstance(jwk, dict):
                continue
            kid = jwk.get("kid")
            kty = jwk.get("kty")
            if isinstance(kid, str) and kty == "RSA":
                parsed[kid] = RSAAlgorithm.from_jwk(jwk)
        return parsed

    async def _get_signing_key(self, kid: str) -> Any | None:
        cached = self._keys_by_kid.get(kid)
        if cached is not None:
            return cached

        async with self._lock:
            cached = self._keys_by_kid.get(kid)
            if cached is not None:
                return cached

            now = time.monotonic()
            if not self._can_refresh_now(now):
                logger.warning(
                    "jwks_refresh_throttled",
                    kid=kid,
                    min_interval_sec=self._settings.jwks_refresh_min_interval_sec,
                )
                return None

            self._last_refresh_monotonic = now
            try:
                refreshed = await self._fetch_jwks()
            except Exception as exc:
                logger.error(
                    "jwks_fetch_failed",
                    jwks_url=self._settings.keycloak_jwks_url,
                    error=str(exc),
                )
                return None

            self._keys_by_kid = refreshed
            return self._keys_by_kid.get(kid)

    async def verify_token(self, token: str) -> AuthenticatedPrincipal:
        """Verify RS256 signature, exp, iss, aud, and extract sub."""
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authorization token header",
            ) from exc

        alg = header.get("alg")
        kid = header.get("kid")
        if alg != "RS256" or not isinstance(kid, str) or not kid:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unsupported token algorithm or missing kid",
            )

        signing_key = await self._get_signing_key(kid)
        if signing_key is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Unknown signing key",
            )

        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=signing_key,
                algorithms=["RS256"],
                audience=self._settings.keycloak_audience,
                issuer=self._settings.keycloak_issuer,
                options={"require": ["exp", "sub", "iss", "aud"]},
            )
        except jwt.PyJWTError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired JWT",
            ) from exc

        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="JWT missing subject claim",
            )

        return AuthenticatedPrincipal(user_id=sub, auth_type="jwt", api_key_id=None)


async def authenticate_api_key(
    plaintext_key: str,
    session: AsyncSession,
) -> AuthenticatedPrincipal:
    """Authenticate an X-API-Key header and throttle last_used_at updates to once per 60s."""
    if not plaintext_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Empty API key",
        )

    key_hash = hash_api_key(plaintext_key)
    result = await session.execute(
        select(ApiKey).where(
            ApiKey.key_hash == key_hash,
            ApiKey.is_active.is_(True),
            ApiKey.revoked_at.is_(None),
        ),
    )
    api_key = result.scalar_one_or_none()
    if api_key is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API key",
        )

    await session.execute(
        update(ApiKey)
        .where(
            ApiKey.id == api_key.id,
            (ApiKey.last_used_at.is_(None))
            | (ApiKey.last_used_at < func.now() - text("INTERVAL '60 seconds'")),
        )
        .values(last_used_at=func.now()),
    )
    await session.commit()

    return AuthenticatedPrincipal(
        user_id=api_key.user_id,
        auth_type="api_key",
        api_key_id=api_key.id,
    )