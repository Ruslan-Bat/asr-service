"""Shared fixtures and helpers for integration and chaos tests."""

from __future__ import annotations

import asyncio
import io
import os
import subprocess
import time
import wave
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.db import create_engine_from_settings, create_session_factory
from backend.shared.rabbitmq import RabbitMQClient
from backend.shared.s3 import S3Storage

COMPOSE_FILES = ("docker-compose.yml", "docker-compose.test.yml")


def make_valid_wav_bytes(duration_sec: float = 1.0, sample_rate: int = 16_000) -> bytes:
    """Generate a valid in-memory 16kHz mono PCM s16le WAV file."""
    nframes = max(1, int(duration_sec * sample_rate))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * nframes)
    return buf.getvalue()


def run_compose(*args: str) -> subprocess.CompletedProcess[str]:
    """Execute a docker compose command against the test stack."""
    cmd = ["docker", "compose"]
    for compose_file in COMPOSE_FILES:
        cmd.extend(["-f", compose_file])
    cmd.extend(args)
    return subprocess.run(  # noqa: S603
        cmd,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.fixture(scope="session")
def api_base_url() -> str:
    """Public Nginx base URL for the running test stack."""
    return os.environ.get("TEST_API_BASE_URL", "http://localhost").rstrip("/")


@pytest.fixture(scope="session")
def integration_settings() -> Settings:
    """Settings configured to connect from host to the running Docker test stack."""
    return Settings(
        database_url=os.environ.get(
            "TEST_DATABASE_URL",
            "postgresql+asyncpg://asr:asr_dev_password@127.0.0.1:5432/asr",
        ),
        rabbitmq_url=os.environ.get(
            "TEST_RABBITMQ_URL",
            "amqp://asr:asr_dev_password@127.0.0.1:5672/",
        ),
        s3_endpoint_url=os.environ.get("TEST_S3_ENDPOINT_URL", "http://localhost:8333"),
        s3_public_endpoint_url=os.environ.get("TEST_S3_ENDPOINT_URL", "http://localhost:8333"),
        s3_access_key=os.environ.get("S3_ACCESS_KEY", "asr_s3_access_key"),
        s3_secret_key=os.environ.get("S3_SECRET_KEY", "asr_s3_secret_key"),
        s3_bucket=os.environ.get("S3_BUCKET", "asr-media"),
        retry_delays_sec="1,2,3",
        webhook_allow_http=True,
    )


@pytest.fixture
async def http_client(api_base_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """Async HTTP client targeting Nginx."""
    async with httpx.AsyncClient(base_url=api_base_url, timeout=30.0) as client:
        yield client


@pytest.fixture
async def db_session_factory(
    integration_settings: Settings,
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Async SQLAlchemy session factory connected to the test PostgreSQL instance."""
    engine: AsyncEngine = create_engine_from_settings(integration_settings)
    factory = create_session_factory(engine)
    try:
        yield factory
    finally:
        await engine.dispose()


@pytest.fixture
def s3_storage(integration_settings: Settings) -> S3Storage:
    """S3Storage client connected through Nginx :8333."""
    return S3Storage(integration_settings)


@pytest.fixture
async def rmq_client(integration_settings: Settings) -> AsyncIterator[RabbitMQClient]:
    """Connected RabbitMQClient against host-mapped RabbitMQ."""
    client = RabbitMQClient(integration_settings)
    await client.connect()
    try:
        yield client
    finally:
        await client.close()


async def fetch_dev_jwt(http_client: httpx.AsyncClient) -> str:
    """Obtain a real RS256 JWT from Keycloak via the DEV-ONLY asr-cli-dev client."""
    resp = await http_client.post(
        "/auth/realms/asr/protocol/openid-connect/token",
        data={
            "client_id": "asr-cli-dev",
            "grant_type": "password",
            "username": "devuser",
            "password": "devpassword",
        },
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200, f"Keycloak token request failed: {resp.status_code} {resp.text}"
    token = resp.json().get("access_token")
    assert isinstance(token, str) and token
    return token


async def poll_job_until(
    http_client: httpx.AsyncClient,
    *,
    headers: dict[str, str],
    job_id: str,
    target_statuses: set[str],
    timeout_sec: float = 45.0,
    poll_interval_sec: float = 0.5,
) -> dict[str, Any]:
    """Poll GET /v1/transcriptions/{job_id} until status enters target_statuses."""
    deadline = time.monotonic() + timeout_sec
    last_payload: dict[str, Any] = {}
    while time.monotonic() < deadline:
        resp = await http_client.get(f"/v1/transcriptions/{job_id}", headers=headers)
        assert resp.status_code == 200, f"GET job failed: {resp.status_code} {resp.text}"
        last_payload = resp.json()
        if last_payload.get("status") in target_statuses:
            return last_payload
        await asyncio.sleep(poll_interval_sec)

    pytest.fail(
        f"Job {job_id} did not reach {target_statuses} within {timeout_sec}s; "
        f"last payload: {last_payload}",
    )