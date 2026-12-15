"""Idempotent S3 bucket bootstrapper invoked by the seaweedfs-init container."""

from __future__ import annotations

import asyncio
import sys

from backend.shared.config import get_settings
from backend.shared.logging import configure_logging, get_logger
from backend.shared.s3 import S3Storage

MAX_INIT_ATTEMPTS = 30
RETRY_SLEEP_SEC = 2.0


async def _run() -> int:
    settings = get_settings()
    configure_logging("seaweedfs-init", settings.log_level)
    logger = get_logger(__name__)
    storage = S3Storage(settings)

    for attempt in range(1, MAX_INIT_ATTEMPTS + 1):
        try:
            created = await storage.ensure_bucket_exists()
            logger.info(
                "s3_bucket_ready",
                bucket=storage.bucket,
                created=created,
                attempt=attempt,
            )
            return 0
        except Exception as exc:
            logger.warning(
                "s3_bucket_init_retry",
                bucket=storage.bucket,
                attempt=attempt,
                error=str(exc),
            )
            await asyncio.sleep(RETRY_SLEEP_SEC)

    logger.error("s3_bucket_init_failed", bucket=storage.bucket, max_attempts=MAX_INIT_ATTEMPTS)
    return 1


def main() -> None:
    """Entry point for python -m backend.shared.init_bucket."""
    sys.exit(asyncio.run(_run()))


if __name__ == "__main__":
    main()