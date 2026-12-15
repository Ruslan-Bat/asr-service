"""Unit tests for /v1/api-keys* endpoints (JWT-only enforcement, user isolation, revocation)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import httpx
from fastapi import FastAPI

from backend.api.auth import AuthenticatedPrincipal
from backend.api.dependencies import get_db_session, require_jwt_user
from backend.api.routes.api_keys import router as api_keys_router
from backend.shared.models import ApiKey
from backend.shared.security import API_KEY_PREFIX, hash_api_key


class _FakeScalarListResult:
    def __init__(self, items: list[ApiKey]) -> None:
        self._items = items

    def scalars(self) -> _FakeScalarListResult:
        return self

    def all(self) -> list[ApiKey]:
        return list(self._items)

    def scalar_one_or_none(self) -> ApiKey | None:
        return self._items[0] if self._items else None


class _InMemoryApiKeySession:
    def __init__(self, store: dict[uuid.UUID, ApiKey]) -> None:
        self._store = store
        self._pending: list[ApiKey] = []

    def add(self, obj: ApiKey) -> None:
        self._pending.append(obj)

    async def commit(self) -> None:
        for item in self._pending:
            if item.created_at is None:
                item.created_at = datetime.now(tz=UTC)
            self._store[item.id] = item
        self._pending.clear()

    async def refresh(self, obj: ApiKey) -> None:
        if obj.created_at is None:
            obj.created_at = datetime.now(tz=UTC)

    async def execute(self, statement: Any) -> _FakeScalarListResult:
        compiled = statement.compile()
        params = dict(compiled.params)
        sql_str = str(compiled).lstrip().upper()

        if sql_str.startswith("UPDATE"):
            target_id = params.get("id_1")
            target_user = params.get("user_id_1")
            for key in self._store.values():
                if key.id == target_id and key.user_id == target_user:
                    key.is_active = False
                    if key.revoked_at is None:
                        key.revoked_at = datetime.now(tz=UTC)
            return _FakeScalarListResult([])

        user_id = params.get("user_id_1")
        key_id = params.get("id_1")
        matches = [
            key
            for key in self._store.values()
            if (user_id is None or key.user_id == user_id)
            and (key_id is None or key.id == key_id)
        ]
        matches.sort(key=lambda item: item.created_at, reverse=True)
        return _FakeScalarListResult(matches)


def _build_test_app(
    store: dict[uuid.UUID, ApiKey],
    *,
    current_user_id: str | None,
) -> FastAPI:
    app = FastAPI()
    app.state.jwks_validator = object()
    app.include_router(api_keys_router)

    async def _override_session() -> AsyncIterator[_InMemoryApiKeySession]:
        yield _InMemoryApiKeySession(store)

    app.dependency_overrides[get_db_session] = _override_session
    if current_user_id is not None:
        uid = current_user_id

        async def _override_jwt() -> AuthenticatedPrincipal:
            return AuthenticatedPrincipal(user_id=uid, auth_type="jwt", api_key_id=None)

        app.dependency_overrides[require_jwt_user] = _override_jwt
    return app


async def test_api_keys_endpoint_rejects_x_api_key_without_bearer_jwt() -> None:
    app = _build_test_app({}, current_user_id=None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/v1/api-keys", headers={"X-API-Key": "asr_live_anything"})
        assert resp.status_code == 401


async def test_api_keys_create_list_isolate_and_revoke() -> None:
    store: dict[uuid.UUID, ApiKey] = {}
    app_alice = _build_test_app(store, current_user_id="alice")
    app_bob = _build_test_app(store, current_user_id="bob")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_alice),
        base_url="http://test",
    ) as alice_client:
        create_resp = await alice_client.post("/v1/api-keys", json={"name": "backend-cli"})
        assert create_resp.status_code == 201
        created = create_resp.json()
        assert created["name"] == "backend-cli"
        assert created["api_key"].startswith(API_KEY_PREFIX)
        assert created["key_prefix"] == created["api_key"][:16]

        key_id = uuid.UUID(created["id"])
        stored_key = store[key_id]
        assert stored_key.key_hash == hash_api_key(created["api_key"])
        assert stored_key.key_hash != created["api_key"]

        list_resp = await alice_client.get("/v1/api-keys")
        assert list_resp.status_code == 200
        items = list_resp.json()["items"]
        assert len(items) == 1
        assert items[0]["id"] == str(key_id)
        assert "api_key" not in items[0]
        assert "key_hash" not in items[0]

    # Bob cannot see or revoke Alice's key.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_bob),
        base_url="http://test",
    ) as bob_client:
        bob_list = await bob_client.get("/v1/api-keys")
        assert bob_list.status_code == 200
        assert bob_list.json()["items"] == []

        bob_revoke = await bob_client.delete(f"/v1/api-keys/{key_id}")
        assert bob_revoke.status_code == 404
        assert store[key_id].is_active is True

    # Alice revokes her own key -> 204 and is_active=False with revoked_at set.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_alice),
        base_url="http://test",
    ) as alice_client:
        revoke_resp = await alice_client.delete(f"/v1/api-keys/{key_id}")
        assert revoke_resp.status_code == 204
        assert store[key_id].is_active is False
        assert store[key_id].revoked_at is not None