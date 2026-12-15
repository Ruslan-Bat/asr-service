"""Unit tests for 2-step WebhookDeliveryRunner (no HTTP inside TX, HMAC, Event-Id, IP/SNI)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.models import WebhookDelivery
from backend.shared.security import (
    ResolvedWebhookTarget,
    WebhookValidationError,
    verify_webhook_signature,
)
from backend.sweeper.webhooks import WebhookDeliveryRunner, compute_webhook_backoff_sec
from backend.tests.unit.conftest import pg_dialect


@dataclass
class _WebhookStore:
    deliveries: dict[uuid.UUID, WebhookDelivery] = field(default_factory=dict)
    open_sessions: int = 0
    saw_for_update_skip_locked: bool = False


class _FakeResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list[Any]:
        return list(self._rows)

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _FakeWebhookSession:
    def __init__(self, store: _WebhookStore) -> None:
        self._store = store

    async def __aenter__(self) -> _FakeWebhookSession:
        self._store.open_sessions += 1
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._store.open_sessions -= 1

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def execute(self, statement: Any) -> _FakeResult:
        compiled = statement.compile(dialect=pg_dialect())
        sql_upper = str(compiled).lstrip().upper()
        params = dict(compiled.params)
        now = datetime.now(tz=UTC)

        if sql_upper.startswith("SELECT WEBHOOK_DELIVERIES"):
            if "FOR UPDATE SKIP LOCKED" in sql_upper:
                self._store.saw_for_update_skip_locked = True
            due = [
                wh
                for wh in self._store.deliveries.values()
                if wh.status == "pending" and wh.next_attempt_at <= now
            ]
            due.sort(key=lambda item: item.next_attempt_at)
            return _FakeResult(due)

        if sql_upper.startswith("UPDATE WEBHOOK_DELIVERIES"):
            # Step 1 claim lease update
            if "LEASE_SEC" in {k.upper() for k in params}:
                lease_sec = int(params["lease_sec"])
                claimed_ids: set[uuid.UUID] = set()
                for val in params.values():
                    if isinstance(val, uuid.UUID):
                        claimed_ids.add(val)
                    elif isinstance(val, (list, tuple)):
                        for item in val:
                            if isinstance(item, uuid.UUID):
                                claimed_ids.add(item)
                for wh_id in claimed_ids:
                    if wh_id in self._store.deliveries:
                        self._store.deliveries[wh_id].next_attempt_at = now + timedelta(
                            seconds=lease_sec,
                        )
                        self._store.deliveries[wh_id].updated_at = now
                return _FakeResult([])

            # Step 3 outcome persistence
            target_wh_id = params.get("id_1")
            wh = (
                self._store.deliveries.get(target_wh_id)
                if isinstance(target_wh_id, uuid.UUID)
                else None
            )
            if wh is None or wh.status != "pending":
                return _FakeResult([])

            wh.status = str(params["status"])
            wh.attempts = int(params["attempts"])
            wh.last_status_code = params.get("last_status_code")
            wh.last_error = params.get("last_error")
            if "backoff_sec" in params:
                wh.next_attempt_at = now + timedelta(seconds=int(params["backoff_sec"]))
            wh.updated_at = now
            return _FakeResult([wh.id])

        return _FakeResult([])


class _FakeSessionFactory:
    def __init__(self, store: _WebhookStore) -> None:
        self._store = store

    def __call__(self) -> _FakeWebhookSession:
        return _FakeWebhookSession(self._store)


def _make_delivery(
    *,
    url: str = "https://hooks.example.com/asr",
    attempts: int = 0,
    due: bool = True,
) -> WebhookDelivery:
    now = datetime.now(tz=UTC)
    return WebhookDelivery(
        id=uuid.uuid4(),
        job_id=uuid.uuid4(),
        url=url,
        payload_json={
            "event": "job.completed",
            "job_id": str(uuid.uuid4()),
            "status": "completed",
            "result_path": "/v1/transcriptions/test",
        },
        status="pending",
        attempts=attempts,
        next_attempt_at=now - timedelta(seconds=5) if due else now + timedelta(minutes=5),
        created_at=now,
        updated_at=now,
    )


def test_compute_webhook_backoff_sec_exponential_and_capped() -> None:
    assert compute_webhook_backoff_sec(1) == 10
    assert compute_webhook_backoff_sec(2) == 20
    assert compute_webhook_backoff_sec(3) == 40
    assert compute_webhook_backoff_sec(10) == 600


async def test_webhook_runner_delivers_outside_tx_with_hmac_event_id_host_and_sni() -> None:
    delivery = _make_delivery()
    store = _WebhookStore(deliveries={delivery.id: delivery})
    secret = "webhook-test-secret"
    captured_requests: list[httpx.Request] = []
    open_sessions_during_http: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        # Prove Step 1 TX is already committed and closed before HTTP I/O starts.
        open_sessions_during_http.append(store.open_sessions)
        captured_requests.append(request)
        return httpx.Response(200, json={"ok": True})

    async def fake_resolve(url: str, *, allow_http: bool = False) -> ResolvedWebhookTarget:
        return ResolvedWebhookTarget(
            original_url=url,
            scheme="https",
            hostname="hooks.example.com",
            port=443,
            path_and_query="/asr",
            resolved_ip="93.184.216.34",
            host_header="hooks.example.com",
            pinned_url="https://93.184.216.34:443/asr",
        )

    settings = Settings(
        webhook_signing_secret=secret,
        webhook_claim_lease_sec=60,
        webhook_max_attempts=5,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    runner = WebhookDeliveryRunner(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        http_client=client,
        resolve_url_fn=fake_resolve,
    )
    try:
        processed = await runner.run_once()
    finally:
        await client.aclose()

    assert processed == 1
    assert store.saw_for_update_skip_locked is True
    assert open_sessions_during_http == [0]
    assert len(captured_requests) == 1

    req = captured_requests[0]
    assert str(req.url) == "https://93.184.216.34/asr"
    assert req.headers["host"] == "hooks.example.com"
    assert req.headers["x-asr-event-id"] == str(delivery.id)
    assert req.extensions.get("sni_hostname") == "hooks.example.com"
    assert verify_webhook_signature(req.content, req.headers["x-asr-signature"], secret)

    assert delivery.status == "delivered"
    assert delivery.attempts == 1
    assert delivery.last_status_code == 200
    assert delivery.last_error is None


async def test_webhook_runner_retries_with_backoff_and_fails_after_max_attempts() -> None:
    d_retry = _make_delivery(attempts=0)
    d_final = _make_delivery(attempts=4)
    store = _WebhookStore(deliveries={d_retry.id: d_retry, d_final.id: d_final})

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    async def fake_resolve(url: str, *, allow_http: bool = False) -> ResolvedWebhookTarget:
        return ResolvedWebhookTarget(
            original_url=url,
            scheme="https",
            hostname="hooks.example.com",
            port=443,
            path_and_query="/asr",
            resolved_ip="93.184.216.34",
            host_header="hooks.example.com",
            pinned_url="https://93.184.216.34:443/asr",
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    runner = WebhookDeliveryRunner(
        settings=Settings(webhook_max_attempts=5),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        http_client=client,
        resolve_url_fn=fake_resolve,
    )
    try:
        processed = await runner.run_once()
    finally:
        await client.aclose()

    assert processed == 2
    assert d_retry.status == "pending"
    assert d_retry.attempts == 1
    assert d_retry.last_status_code == 502
    assert d_retry.next_attempt_at > datetime.now(tz=UTC)

    assert d_final.status == "failed"
    assert d_final.attempts == 5
    assert d_final.last_status_code == 502


async def test_webhook_runner_marks_ssrf_failure_permanently_failed_without_http() -> None:
    delivery = _make_delivery(url="https://127.0.0.1/internal", attempts=0)
    store = _WebhookStore(deliveries={delivery.id: delivery})
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200)

    async def failing_resolve(url: str, *, allow_http: bool = False) -> ResolvedWebhookTarget:
        raise WebhookValidationError("non-global IP address")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    runner = WebhookDeliveryRunner(
        settings=Settings(webhook_max_attempts=5),
        session_factory=cast(async_sessionmaker[AsyncSession], _FakeSessionFactory(store)),
        http_client=client,
        resolve_url_fn=failing_resolve,
    )
    try:
        processed = await runner.run_once()
    finally:
        await client.aclose()

    assert processed == 1
    assert http_calls == 0
    assert delivery.status == "failed"
    assert delivery.attempts == 1
    assert delivery.last_error is not None
    assert "SSRF" in delivery.last_error