"""Sweeper entry point running recovery, cleanup, orphan scan, webhooks, DLQ consumer, and :8002."""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import cast

import uvicorn
from faststream import AckPolicy, FastStream
from faststream.rabbit import (
    Channel,
    ExchangeType,
    QueueType,
    RabbitBroker,
    RabbitExchange,
    RabbitQueue,
)
from faststream.rabbit.annotations import RabbitMessage
from faststream.rabbit.schemas.queue import QuorumQueueArgs
from pydantic import ValidationError
from sqlalchemy import text

from backend.shared.config import Settings, get_settings
from backend.shared.db import create_engine_from_settings, create_session_factory
from backend.shared.logging import configure_logging, get_logger
from backend.shared.rabbitmq import (
    ASR_DLQ_QUEUE,
    ASR_DLQ_ROUTING_KEY,
    ASR_DLX_EXCHANGE,
    RabbitMQClient,
    dlq_queue_arguments,
)
from backend.shared.s3 import S3Storage
from backend.shared.schemas import JobQueueMessage
from backend.sweeper.cleanup import StorageAndPiiCleanupRunner
from backend.sweeper.dlq import DLQSafetyProcessor
from backend.sweeper.http_server import create_sweeper_http_app
from backend.sweeper.locks import DedicatedAdvisoryLock
from backend.sweeper.metrics import DLQ_MESSAGES_TOTAL
from backend.sweeper.recovery import JobRecoveryRunner
from backend.sweeper.webhooks import WebhookDeliveryRunner

logger = get_logger(__name__)


class _NoSignalUvicornServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


async def _periodic_loop(
    *,
    name: str,
    interval_sec: float,
    shutdown_event: asyncio.Event,
    coro_fn: Callable[[], Awaitable[object]],
) -> None:
    """Run an async maintenance step repeatedly until shutdown_event is set."""
    while not shutdown_event.is_set():
        try:
            await coro_fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("sweeper_loop_iteration_failed", loop=name, error=str(exc))

        try:
            await asyncio.wait_for(shutdown_event.wait(), timeout=interval_sec)
            return
        except TimeoutError:
            pass


async def run_sweeper(settings: Settings | None = None) -> int:
    """Bootstrap Sweeper loops, FastStream DLQ consumer, and :8002 observability HTTP server."""
    resolved = settings or get_settings()
    configure_logging("sweeper", resolved.log_level)

    shutdown_event = asyncio.Event()

    pooled_engine = create_engine_from_settings(resolved, use_null_pool=False)
    null_pool_engine = create_engine_from_settings(resolved, use_null_pool=True)
    session_factory = create_session_factory(pooled_engine)
    advisory_lock = DedicatedAdvisoryLock(null_pool_engine)

    s3_storage = S3Storage(resolved)
    rmq_client = RabbitMQClient(resolved)
    await rmq_client.connect()

    recovery_runner = JobRecoveryRunner(
        settings=resolved,
        session_factory=session_factory,
        rabbitmq_client=rmq_client,
        advisory_lock=advisory_lock,
    )
    cleanup_runner = StorageAndPiiCleanupRunner(
        settings=resolved,
        session_factory=session_factory,
        s3_storage=s3_storage,
        advisory_lock=advisory_lock,
    )
    webhook_runner = WebhookDeliveryRunner(
        settings=resolved,
        session_factory=session_factory,
    )
    dlq_processor = DLQSafetyProcessor(session_factory)

    broker = RabbitBroker(
        resolved.rabbitmq_url,
        graceful_timeout=20.0,
        default_channel=Channel(prefetch_count=5),
    )
    dlx_exchange = RabbitExchange(
        ASR_DLX_EXCHANGE,
        type=ExchangeType.DIRECT,
        durable=True,
    )
    dlq_queue = RabbitQueue(
        name=ASR_DLQ_QUEUE,
        durable=True,
        routing_key=ASR_DLQ_ROUTING_KEY,
        queue_type=QueueType.QUORUM,
        arguments=cast(QuorumQueueArgs, dlq_queue_arguments()),
    )
    fs_app = FastStream(broker)

    @broker.subscriber(
        queue=dlq_queue,
        exchange=dlx_exchange,
        ack_policy=AckPolicy.MANUAL,
    )
    async def handle_dlq_message(msg: RabbitMessage) -> None:
        try:
            raw_payload = json.loads(msg.body.decode("utf-8"))
            parsed = JobQueueMessage.model_validate(raw_payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
            logger.error("dlq_invalid_message_payload", error=str(exc))
            DLQ_MESSAGES_TOTAL.labels(action="invalid_payload").inc()
            await msg.ack()
            return

        await dlq_processor.process_dlq_message(parsed, ack_fn=msg.ack)

    async def _db_health() -> bool:
        try:
            async with session_factory() as session:
                await session.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def _s3_health() -> bool:
        try:
            await s3_storage.head_bucket()
            return True
        except Exception:
            return False

    http_app = create_sweeper_http_app(
        db_health_fn=_db_health,
        s3_health_fn=_s3_health,
        rmq_health_fn=rmq_client.check_health,
    )
    uvicorn_config = uvicorn.Config(
        http_app,
        host="0.0.0.0",  # noqa: S104
        port=resolved.sweeper_metrics_port,
        log_level=resolved.log_level.lower(),
        access_log=False,
    )
    http_server = _NoSignalUvicornServer(uvicorn_config)

    loop = asyncio.get_running_loop()

    def _on_signal(signame: str) -> None:
        logger.info("sweeper_signal_received", signal=signame)
        shutdown_event.set()
        http_server.should_exit = True
        fs_app.exit()

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _on_signal, sig.name)

    background_tasks = [
        asyncio.create_task(
            _periodic_loop(
                name="job_recovery",
                interval_sec=float(resolved.sweeper_recovery_interval_sec),
                shutdown_event=shutdown_event,
                coro_fn=recovery_runner.run_once,
            ),
        ),
        asyncio.create_task(
            _periodic_loop(
                name="storage_and_pii_cleanup",
                interval_sec=float(resolved.sweeper_cleanup_interval_sec),
                shutdown_event=shutdown_event,
                coro_fn=cleanup_runner.run_cleanup_cycle,
            ),
        ),
        asyncio.create_task(
            _periodic_loop(
                name="orphan_s3_scan",
                interval_sec=float(resolved.sweeper_orphan_scan_interval_sec),
                shutdown_event=shutdown_event,
                coro_fn=cleanup_runner.run_orphan_scan_once,
            ),
        ),
        asyncio.create_task(
            _periodic_loop(
                name="webhook_delivery",
                interval_sec=float(resolved.sweeper_webhook_interval_sec),
                shutdown_event=shutdown_event,
                coro_fn=webhook_runner.run_once,
            ),
        ),
        asyncio.create_task(http_server.serve()),
    ]

    logger.info(
        "sweeper_started",
        metrics_port=resolved.sweeper_metrics_port,
        recovery_interval_sec=resolved.sweeper_recovery_interval_sec,
        cleanup_interval_sec=resolved.sweeper_cleanup_interval_sec,
        webhook_interval_sec=resolved.sweeper_webhook_interval_sec,
    )

    try:
        await fs_app.run()
    finally:
        shutdown_event.set()
        http_server.should_exit = True
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        await webhook_runner.close()
        await rmq_client.close()
        await pooled_engine.dispose()
        await null_pool_engine.dispose()

    return 0


def main() -> None:
    """CLI entry point for python -m backend.sweeper.main."""
    sys.exit(asyncio.run(run_sweeper()))


if __name__ == "__main__":
    main()