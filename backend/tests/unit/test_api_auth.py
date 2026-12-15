"""Unit tests for Keycloak RS256 JWKS verification, refresh cooldown, and X-API-Key auth."""

from __future__ import annotations

import time
import uuid
from typing import Any, cast

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from jwt.algorithms import RSAAlgorithm
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.auth import JWKSValidator, authenticate_api_key
from backend.shared.config import Settings
from backend.shared.models import ApiKey
from backend.shared.security import generate_api_key


def _generate_rsa_keypair() -> tuple[rsa.RSAPrivateKey, dict[str, Any]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk_dict = RSAAlgorithm.to_jwk(private_key.public_key(), as_dict=True)
    return private_key, jwk_dict


def _mint_jwt(
    private_key: rsa.RSAPrivateKey,
    *,
    kid: str,
    sub: str = "user-123",
    iss: str = "http://localhost/auth/realms/asr",
    aud: str = "asr-api",
    exp_offset_sec: int = 300,
) -> str:
    now = int(time.time())
    payload = {
        "sub": sub,
        "iss": iss,
        "aud": aud,
        "iat": now,
        "exp": now + exp_offset_sec,
    }
    return jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})


async def test_jwks_validator_verifies_valid_rs256_token() -> None:
    private_key, jwk_dict = _generate_rsa_keypair()
    jwk_dict["kid"] = "key-1"
    jwks_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal jwks_calls
        jwks_calls += 1
        return httpx.Response(200, json={"keys": [jwk_dict]})

    settings = Settings(jwks_refresh_min_interval_sec=30)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    validator = JWKSValidator(settings, http_client=client)
    try:
        token = _mint_jwt(private_key, kid="key-1", sub="alice-sub")
        principal = await validator.verify_token(token)
        assert principal.user_id == "alice-sub"
        assert principal.auth_type == "jwt"
        assert principal.api_key_id is None
        assert jwks_calls == 1

        # Second call with same kid must hit local cache without extra HTTP request.
        principal_2 = await validator.verify_token(token)
        assert principal_2.user_id == "alice-sub"
        assert jwks_calls == 1
    finally:
        await client.aclose()


async def test_jwks_validator_rejects_expired_wrong_iss_wrong_aud_and_hs256() -> None:
    private_key, jwk_dict = _generate_rsa_keypair()
    jwk_dict["kid"] = "key-1"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"keys": [jwk_dict]})

    settings = Settings()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    validator = JWKSValidator(settings, http_client=client)
    try:
        expired = _mint_jwt(private_key, kid="key-1", exp_offset_sec=-10)
        with pytest.raises(HTTPException) as exc_exp:
            await validator.verify_token(expired)
        assert exc_exp.value.status_code == 401

        wrong_iss = _mint_jwt(private_key, kid="key-1", iss="http://evil.example/realms/asr")
        with pytest.raises(HTTPException) as exc_iss:
            await validator.verify_token(wrong_iss)
        assert exc_iss.value.status_code == 401

        wrong_aud = _mint_jwt(private_key, kid="key-1", aud="wrong-client")
        with pytest.raises(HTTPException) as exc_aud:
            await validator.verify_token(wrong_aud)
        assert exc_aud.value.status_code == 401

        hs256_token = jwt.encode(
            {
                "sub": "u1",
                "iss": settings.keycloak_issuer,
                "aud": settings.keycloak_audience,
                "exp": int(time.time()) + 300,
            },
            "symmetric-secret",
            algorithm="HS256",
            headers={"kid": "key-1"},
        )
        with pytest.raises(HTTPException) as exc_alg:
            await validator.verify_token(hs256_token)
        assert exc_alg.value.status_code == 401
    finally:
        await client.aclose()


async def test_jwks_refresh_cooldown_prevents_unknown_kid_dos(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    priv_1, jwk_1 = _generate_rsa_keypair()
    jwk_1["kid"] = "key-1"
    priv_2, jwk_2 = _generate_rsa_keypair()
    jwk_2["kid"] = "key-2"

    current_time = 100.0
    monkeypatch.setattr("backend.api.auth.time.monotonic", lambda: current_time)

    jwks_calls = 0
    active_keys = [jwk_1]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal jwks_calls
        jwks_calls += 1
        return httpx.Response(200, json={"keys": active_keys})

    settings = Settings(jwks_refresh_min_interval_sec=30)
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    validator = JWKSValidator(settings, http_client=client)
    try:
        # Initial load fetches key-1.
        await validator.verify_token(_mint_jwt(priv_1, kid="key-1"))
        assert jwks_calls == 1

        # Rotate key on IdP, but within cooldown window unknown kid must NOT trigger HTTP fetch.
        active_keys = [jwk_1, jwk_2]
        current_time = 110.0
        with pytest.raises(HTTPException) as exc_throttled:
            await validator.verify_token(_mint_jwt(priv_2, kid="key-2"))
        assert exc_throttled.value.status_code == 401
        assert jwks_calls == 1

        # After cooldown expires (>= 30s), JWKS refreshes and key-2 succeeds.
        current_time = 131.0
        principal = await validator.verify_token(_mint_jwt(priv_2, kid="key-2"))
        assert principal.user_id == "user-123"
        assert jwks_calls == 2
    finally:
        await client.aclose()


class _FakeExecuteResult:
    def __init__(self, row: ApiKey | None) -> None:
        self._row = row

    def scalar_one_or_none(self) -> ApiKey | None:
        return self._row


class _FakeAuthSession:
    def __init__(self, api_key: ApiKey | None) -> None:
        self._api_key = api_key
        self.executed_sql: list[str] = []
        self.commits = 0

    async def execute(self, statement: Any) -> _FakeExecuteResult:
        sql_str = str(statement)
        self.executed_sql.append(sql_str)
        if sql_str.lstrip().upper().startswith("SELECT"):
            return _FakeExecuteResult(self._api_key)
        return _FakeExecuteResult(None)

    async def commit(self) -> None:
        self.commits += 1


async def test_authenticate_api_key_success_and_throttled_last_used_update() -> None:
    plaintext, prefix, key_hash = generate_api_key()
    key_record = ApiKey(
        id=uuid.uuid4(),
        user_id="user-42",
        name="ci-key",
        key_prefix=prefix,
        key_hash=key_hash,
        is_active=True,
    )
    fake_session = _FakeAuthSession(key_record)

    principal = await authenticate_api_key(plaintext, cast(AsyncSession, fake_session))
    assert principal.user_id == "user-42"
    assert principal.auth_type == "api_key"
    assert principal.api_key_id == key_record.id
    assert fake_session.commits == 1
    assert len(fake_session.executed_sql) == 2
    assert "UPDATE api_keys" in fake_session.executed_sql[1]
    assert "INTERVAL '60 seconds'" in fake_session.executed_sql[1]


async def test_authenticate_api_key_rejects_unknown_or_empty_key() -> None:
    fake_session = _FakeAuthSession(None)

    with pytest.raises(HTTPException) as exc_empty:
        await authenticate_api_key("", cast(AsyncSession, fake_session))
    assert exc_empty.value.status_code == 401

    with pytest.raises(HTTPException) as exc_unknown:
        await authenticate_api_key("asr_live_invalid", cast(AsyncSession, fake_session))
    assert exc_unknown.value.status_code == 401
    assert fake_session.commits == 0