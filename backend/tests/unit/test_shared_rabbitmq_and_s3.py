"""Unit tests for RabbitMQ quorum topology arguments, mandatory publishing, S3 keys, and Settings."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from aio_pika import DeliveryMode

from backend.shared.config import Settings
from backend.shared.rabbitmq import (
    ASR_DIRECT_EXCHANGE,
    ASR_DLQ_QUEUE,
    ASR_DLQ_ROUTING_KEY,
    ASR_DLX_EXCHANGE,
    ASR_JOBS_QUEUE,
    ASR_JOBS_ROUTING_KEY,
    ASR_RETRY_EXCHANGE,
    RabbitMQClient,
    declare_topology,
    dlq_queue_arguments,
    jobs_queue_arguments,
    retry_queue_arguments,
    retry_queue_name,
    retry_routing_key,
)
from backend.shared.s3 import build_s3_input_key, extract_job_id_from_s3_key


def test_rabbitmq_queue_arguments_enforce_quorum_and_at_least_once_dlx() -> None:
    settings = Settings(
        rabbitmq_quorum_delivery_limit=10,
        rabbitmq_consumer_timeout_ms=7_200_000,
    )
    jobs_args = jobs_queue_arguments(settings)
    assert jobs_args["x-queue-type"] == "quorum"
    assert jobs_args["x-delivery-limit"] == 10
    assert jobs_args["x-overflow"] == "reject-publish"
    assert jobs_args["x-dead-letter-exchange"] == ASR_DLX_EXCHANGE
    assert jobs_args["x-dead-letter-routing-key"] == ASR_DLQ_ROUTING_KEY
    assert jobs_args["x-dead-letter-strategy"] == "at-least-once"
    assert jobs_args["x-consumer-timeout"] == 7_200_000

    retry_args = retry_queue_arguments(30)
    assert retry_args["x-queue-type"] == "quorum"
    assert retry_args["x-message-ttl"] == 30_000
    assert retry_args["x-overflow"] == "reject-publish"
    assert retry_args["x-dead-letter-exchange"] == ASR_DIRECT_EXCHANGE
    assert retry_args["x-dead-letter-routing-key"] == ASR_JOBS_ROUTING_KEY
    assert retry_args["x-dead-letter-strategy"] == "at-least-once"

    assert dlq_queue_arguments() == {"x-queue-type": "quorum"}


class _FakeQueue:
    def __init__(self, name: str, arguments: dict[str, Any]) -> None:
        self.name = name
        self.arguments = arguments
        self.bindings: list[tuple[str, str]] = []

    async def bind(self, exchange: _FakeExchange, *, routing_key: str) -> None:
        self.bindings.append((exchange.name, routing_key))


class _FakeExchange:
    def __init__(self, name: str) -> None:
        self.name = name
        self.published: list[tuple[Any, str, bool]] = []

    async def publish(self, message: Any, *, routing_key: str, mandatory: bool = False) -> None:
        self.published.append((message, routing_key, mandatory))


class _FakeChannel:
    def __init__(self) -> None:
        self.is_closed = False
        self.exchanges: dict[str, _FakeExchange] = {}
        self.queues: dict[str, _FakeQueue] = {}

    async def declare_exchange(
        self,
        name: str,
        exchange_type: Any,
        *,
        durable: bool = False,
    ) -> _FakeExchange:
        assert durable is True
        ex = _FakeExchange(name)
        self.exchanges[name] = ex
        return ex

    async def declare_queue(
        self,
        name: str,
        *,
        durable: bool = False,
        arguments: dict[str, Any] | None = None,
    ) -> _FakeQueue:
        assert durable is True
        q = _FakeQueue(name, arguments or {})
        self.queues[name] = q
        return q


async def test_declare_topology_binds_jobs_dlq_and_all_retry_queues() -> None:
    channel = _FakeChannel()
    settings = Settings(retry_delays_sec="10,30,120")

    await declare_topology(channel, settings)  # type: ignore[arg-type]

    assert set(channel.exchanges.keys()) == {
        ASR_DIRECT_EXCHANGE,
        ASR_RETRY_EXCHANGE,
        ASR_DLX_EXCHANGE,
    }
    assert set(channel.queues.keys()) == {
        ASR_JOBS_QUEUE,
        ASR_DLQ_QUEUE,
        retry_queue_name(10),
        retry_queue_name(30),
        retry_queue_name(120),
    }
    assert channel.queues[ASR_JOBS_QUEUE].bindings == [(ASR_DIRECT_EXCHANGE, ASR_JOBS_ROUTING_KEY)]
    assert channel.queues[ASR_DLQ_QUEUE].bindings == [(ASR_DLX_EXCHANGE, ASR_DLQ_ROUTING_KEY)]
    assert channel.queues[retry_queue_name(30)].bindings == [
        (ASR_RETRY_EXCHANGE, retry_routing_key(30)),
    ]


async def test_rabbitmq_client_publishes_persistent_mandatory_messages() -> None:
    client = RabbitMQClient(Settings())

    class _OpenConn:
        is_closed = False

    class _OpenChan:
        is_closed = False

    direct_ex = _FakeExchange(ASR_DIRECT_EXCHANGE)
    retry_ex = _FakeExchange(ASR_RETRY_EXCHANGE)
    dlx_ex = _FakeExchange(ASR_DLX_EXCHANGE)

    client._connection = _OpenConn()  # type: ignore[assignment]
    client._channel = _OpenChan()  # type: ignore[assignment]
    client._direct_exchange = direct_ex  # type: ignore[assignment]
    client._retry_exchange = retry_ex  # type: ignore[assignment]
    client._dlx_exchange = dlx_ex  # type: ignore[assignment]

    job_id = uuid.uuid4()
    await client.publish_job(job_id, 1)
    await client.publish_retry(job_id, 2, 30)
    await client.publish_dlq(job_id, 3)

    for exchange, expected_rk, expected_seq in (
        (direct_ex, ASR_JOBS_ROUTING_KEY, 1),
        (retry_ex, retry_routing_key(30), 2),
        (dlx_ex, ASR_DLQ_ROUTING_KEY, 3),
    ):
        assert len(exchange.published) == 1
        msg, rk, mandatory = exchange.published[0]
        assert rk == expected_rk
        assert mandatory is True
        assert msg.delivery_mode == DeliveryMode.PERSISTENT
        assert f'"publish_seq":{expected_seq}' in msg.body.decode("utf-8")


def test_s3_input_key_roundtrip_and_invalid_key_handling() -> None:
    job_id = uuid.uuid4()
    ts = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
    key = build_s3_input_key(job_id, created_at=ts)

    assert key == f"raw/2026/12/13/{job_id}/source"
    assert extract_job_id_from_s3_key(key) == job_id
    assert extract_job_id_from_s3_key("raw/2026/12/13/not-a-uuid/source") is None
    assert extract_job_id_from_s3_key("other/prefix/file.wav") is None


def test_settings_retry_delays_validation_and_clamping() -> None:
    settings = Settings(retry_delays_sec="10, 30, 120")
    assert settings.retry_delays_list == [10, 30, 120]
    assert settings.retry_delay_for_attempt(1) == 10
    assert settings.retry_delay_for_attempt(2) == 30
    assert settings.retry_delay_for_attempt(3) == 120
    assert settings.retry_delay_for_attempt(99) == 120

    with pytest.raises(ValueError, match="positive"):
        Settings(retry_delays_sec="10,0,30")