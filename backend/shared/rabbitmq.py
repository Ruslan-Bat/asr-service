"""RabbitMQ Quorum + At-Least-Once DLX + Delayed Retry topology and publisher."""

from __future__ import annotations

import uuid
from typing import Any

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from aio_pika.abc import AbstractChannel, AbstractExchange, AbstractRobustConnection

from backend.shared.config import Settings
from backend.shared.schemas import JobQueueMessage

ASR_DIRECT_EXCHANGE = "asr.direct"
ASR_RETRY_EXCHANGE = "asr.retry.exchange"
ASR_DLX_EXCHANGE = "asr.dlx"

ASR_JOBS_QUEUE = "asr.jobs"
ASR_JOBS_ROUTING_KEY = "jobs"

ASR_DLQ_QUEUE = "asr.dlq"
ASR_DLQ_ROUTING_KEY = "dead"


def retry_queue_name(delay_sec: int) -> str:
    """Return queue name for a delayed retry bucket."""
    return f"asr.retry.{delay_sec}s"


def retry_routing_key(delay_sec: int) -> str:
    """Return routing key for a delayed retry bucket."""
    return f"retry.{delay_sec}s"


def jobs_queue_arguments(settings: Settings) -> dict[str, Any]:
    """Return mandatory RabbitMQ Quorum arguments for asr.jobs."""
    return {
        "x-queue-type": "quorum",
        "x-delivery-limit": settings.rabbitmq_quorum_delivery_limit,
        "x-overflow": "reject-publish",
        "x-dead-letter-exchange": ASR_DLX_EXCHANGE,
        "x-dead-letter-routing-key": ASR_DLQ_ROUTING_KEY,
        "x-dead-letter-strategy": "at-least-once",
        "x-consumer-timeout": settings.rabbitmq_consumer_timeout_ms,
    }


def retry_queue_arguments(delay_sec: int) -> dict[str, Any]:
    """Return mandatory RabbitMQ Quorum arguments for a delayed retry queue."""
    return {
        "x-queue-type": "quorum",
        "x-message-ttl": delay_sec * 1000,
        "x-overflow": "reject-publish",
        "x-dead-letter-exchange": ASR_DIRECT_EXCHANGE,
        "x-dead-letter-routing-key": ASR_JOBS_ROUTING_KEY,
        "x-dead-letter-strategy": "at-least-once",
    }


def dlq_queue_arguments() -> dict[str, Any]:
    """Return RabbitMQ Quorum arguments for asr.dlq."""
    return {
        "x-queue-type": "quorum",
    }


async def declare_topology(channel: AbstractChannel, settings: Settings) -> None:
    """Idempotently declare all exchanges, quorum queues, and bindings."""
    direct_exchange = await channel.declare_exchange(
        ASR_DIRECT_EXCHANGE,
        ExchangeType.DIRECT,
        durable=True,
    )
    retry_exchange = await channel.declare_exchange(
        ASR_RETRY_EXCHANGE,
        ExchangeType.DIRECT,
        durable=True,
    )
    dlx_exchange = await channel.declare_exchange(
        ASR_DLX_EXCHANGE,
        ExchangeType.DIRECT,
        durable=True,
    )

    jobs_queue = await channel.declare_queue(
        ASR_JOBS_QUEUE,
        durable=True,
        arguments=jobs_queue_arguments(settings),
    )
    await jobs_queue.bind(direct_exchange, routing_key=ASR_JOBS_ROUTING_KEY)

    dlq_queue = await channel.declare_queue(
        ASR_DLQ_QUEUE,
        durable=True,
        arguments=dlq_queue_arguments(),
    )
    await dlq_queue.bind(dlx_exchange, routing_key=ASR_DLQ_ROUTING_KEY)

    for delay_sec in settings.retry_delays_list:
        r_queue = await channel.declare_queue(
            retry_queue_name(delay_sec),
            durable=True,
            arguments=retry_queue_arguments(delay_sec),
        )
        await r_queue.bind(retry_exchange, routing_key=retry_routing_key(delay_sec))


class RabbitMQClient:
    """Robust AMQP client with Publisher Confirms, mandatory=True, and queue depth queries."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None
        self._direct_exchange: AbstractExchange | None = None
        self._retry_exchange: AbstractExchange | None = None
        self._dlx_exchange: AbstractExchange | None = None

    async def connect(self) -> None:
        """Open robust connection, enable publisher confirms, and declare topology."""
        self._connection = await aio_pika.connect_robust(self._settings.rabbitmq_url)
        self._channel = await self._connection.channel(publisher_confirms=True)
        await declare_topology(self._channel, self._settings)
        self._direct_exchange = await self._channel.get_exchange(ASR_DIRECT_EXCHANGE)
        self._retry_exchange = await self._channel.get_exchange(ASR_RETRY_EXCHANGE)
        self._dlx_exchange = await self._channel.get_exchange(ASR_DLX_EXCHANGE)

    async def close(self) -> None:
        """Close channel and connection cleanly."""
        if self._channel is not None and not self._channel.is_closed:
            await self._channel.close()
        if self._connection is not None and not self._connection.is_closed:
            await self._connection.close()
        self._channel = None
        self._connection = None
        self._direct_exchange = None
        self._retry_exchange = None
        self._dlx_exchange = None

    async def _ensure_connected(self) -> None:
        if (
            self._connection is None
            or self._connection.is_closed
            or self._channel is None
            or self._channel.is_closed
        ):
            await self.connect()

    async def publish_job(self, job_id: uuid.UUID, publish_seq: int) -> None:
        """Publish a job message to asr.direct/jobs with confirms and mandatory=True."""
        await self._ensure_connected()
        assert self._direct_exchange is not None
        payload = JobQueueMessage(job_id=job_id, publish_seq=publish_seq).model_dump_json()
        message = Message(
            body=payload.encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
        )
        await self._direct_exchange.publish(
            message,
            routing_key=ASR_JOBS_ROUTING_KEY,
            mandatory=True,
        )

    async def publish_retry(self, job_id: uuid.UUID, publish_seq: int, delay_sec: int) -> None:
        """Publish a job message to asr.retry.exchange/retry.{delay_sec}s."""
        await self._ensure_connected()
        assert self._retry_exchange is not None
        payload = JobQueueMessage(job_id=job_id, publish_seq=publish_seq).model_dump_json()
        message = Message(
            body=payload.encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
        )
        await self._retry_exchange.publish(
            message,
            routing_key=retry_routing_key(delay_sec),
            mandatory=True,
        )

    async def publish_dlq(self, job_id: uuid.UUID, publish_seq: int) -> None:
        """Publish a terminal failed job message to asr.dlx/dead."""
        await self._ensure_connected()
        assert self._dlx_exchange is not None
        payload = JobQueueMessage(job_id=job_id, publish_seq=publish_seq).model_dump_json()
        message = Message(
            body=payload.encode("utf-8"),
            content_type="application/json",
            delivery_mode=DeliveryMode.PERSISTENT,
        )
        await self._dlx_exchange.publish(
            message,
            routing_key=ASR_DLQ_ROUTING_KEY,
            mandatory=True,
        )

    async def get_queue_depth(self, queue_name: str = ASR_JOBS_QUEUE) -> int:
        """Return approximate ready message count via passive queue declaration."""
        await self._ensure_connected()
        assert self._connection is not None
        async with self._connection.channel() as passive_channel:
            queue = await passive_channel.declare_queue(queue_name, passive=True)
            count = queue.declaration_result.message_count
            return int(count) if count is not None else 0

    async def check_health(self) -> bool:
        """Verify RabbitMQ connectivity using a passive declaration on asr.jobs."""
        try:
            await self.get_queue_depth(ASR_JOBS_QUEUE)
            return True
        except Exception:
            return False