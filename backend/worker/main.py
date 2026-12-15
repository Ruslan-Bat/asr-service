"""GPU worker entry point running FastStream RabbitMQ consumer and internal :8001 HTTP server."""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
import sys
from collections.abc import Iterator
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
    ASR_DIRECT_EXCHANGE,
    ASR_JOBS_QUEUE,
    ASR_JOBS_ROUTING_KEY,
    RabbitMQClient,
    jobs_queue_arguments,
)
from backend.shared.s3 import S3Storage
from backend.shared.schemas import JobQueueMessage
from backend.worker.engine import create_asr_engine
from backend.worker.http_server import create_worker_http_app
from backend.worker.processor import (
    DependencyOutageExitError,
    WorkerJobProcessor,
    generate_worker_id,
)

logger = get_logger(__name__)

class _NoSignalUvicornServer(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

FASTSTREAM_GRACEFUL_TIMEOUT_SEC = 270.0


async def run_worker(settings: Settings | None = None) -> int:
    """Bootstrap ASR model, RabbitMQ topology, FastStream consumer, and :8001 HTTP server."""
    resolved = settings or get_settings()
    configure_logging("worker", resolved.log_level)

    worker_id = generate_worker_id()
    shutdown_event = asyncio.Event()
    exit_code = 0

    engine = create_asr_engine(resolved)
    await asyncio.to_thread(engine.load)

    db_engine = create_engine_from_settings(resolved)
    session_factory = create_session_factory(db_engine)
    s3_storage = S3Storage(resolved)
    rmq_publisher = RabbitMQClient(resolved)
    await rmq_publisher.connect()

    processor = WorkerJobProcessor(
        settings=resolved,
        session_factory=session_factory,
        s3_storage=s3_storage,
        rabbitmq_publisher=rmq_publisher,
        engine=engine,
        worker_id=worker_id,
        shutdown_event=shutdown_event,
    )

    broker = RabbitBroker(
        resolved.rabbitmq_url,
        graceful_timeout=FASTSTREAM_GRACEFUL_TIMEOUT_SEC,
        default_channel=Channel(prefetch_count=1),
    )

    jobs_exchange = RabbitExchange(
        ASR_DIRECT_EXCHANGE,
        type=ExchangeType.DIRECT,
        durable=True,
    )
    jobs_queue = RabbitQueue(
        name=ASR_JOBS_QUEUE,
        durable=True,
        routing_key=ASR_JOBS_ROUTING_KEY,
        queue_type=QueueType.QUORUM,
        arguments=cast(QuorumQueueArgs, jobs_queue_arguments(resolved)),
    )

    fs_app = FastStream(broker)

    @broker.subscriber(
        queue=jobs_queue,
        exchange=jobs_exchange,
        ack_policy=AckPolicy.MANUAL,
    )
    async def handle_job_message(msg: RabbitMessage) -> None:
        nonlocal exit_code
        try:
            raw_payload = json.loads(msg.body.decode("utf-8"))
            parsed = JobQueueMessage.model_validate(raw_payload)
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
            logger.error("invalid_job_message_payload", error=str(exc), worker_id=worker_id)
            await msg.ack()
            return

        try:
            await processor.process_message(parsed, ack_fn=msg.ack)
        except DependencyOutageExitError as exc:
            logger.error(
                "worker_exiting_due_to_dependency_outage",
                error=str(exc),
                worker_id=worker_id,
            )
            exit_code = 1
            shutdown_event.set()
            fs_app.exit()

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

    http_app = create_worker_http_app(
        engine=engine,
        db_health_fn=_db_health,
        s3_health_fn=_s3_health,
        rmq_health_fn=rmq_publisher.check_health,
    )
    uvicorn_config = uvicorn.Config(
        http_app,
        host="0.0.0.0",  # noqa: S104
        port=resolved.worker_metrics_port,
        log_level=resolved.log_level.lower(),
        access_log=False,
    )
    http_server = _NoSignalUvicornServer(uvicorn_config)

    loop = asyncio.get_running_loop()

    def _on_signal(signame: str) -> None:
        logger.info("worker_signal_received", signal=signame, worker_id=worker_id)
        shutdown_event.set()
        http_server.should_exit = True
        fs_app.exit()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, _on_signal, sig.name)
        except NotImplementedError:
            # Windows event loop does not support add_signal_handler.
            pass

    http_task = asyncio.create_task(http_server.serve())
    logger.info(
        "worker_started",
        worker_id=worker_id,
        engine=resolved.asr_engine,
        metrics_port=resolved.worker_metrics_port,
    )
    try:
        await fs_app.run()
    finally:
        shutdown_event.set()
        http_server.should_exit = True
        try:
            await http_task
        except Exception as exc:
            logger.warning("worker_http_server_shutdown_error", error=str(exc))
        await rmq_publisher.close()
        await db_engine.dispose()

    return exit_code


def main() -> None:
    """CLI entry point for python -m backend.worker.main."""
    sys.exit(asyncio.run(run_worker()))


if __name__ == "__main__":
    main()