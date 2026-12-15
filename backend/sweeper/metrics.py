"""Prometheus metrics for the Sweeper service (:8002/metrics)."""

from __future__ import annotations

from prometheus_client import Counter

SWEEPER_RECOVERED_JOBS_TOTAL = Counter(
    "asr_sweeper_recovered_jobs_total",
    "Total stuck or expired jobs recovered by Sweeper.",
    labelnames=("from_status",),
)

SWEEPER_REPUBLISH_LIMIT_EXCEEDED_TOTAL = Counter(
    "asr_sweeper_republish_limit_exceeded_total",
    "Total queued jobs transitioned to failed after reaching MAX_REPUBLISH_COUNT.",
)

SWEEPER_S3_DELETED_OBJECTS_TOTAL = Counter(
    "asr_sweeper_s3_deleted_objects_total",
    "Total S3 objects or multipart uploads cleaned up by Sweeper.",
    labelnames=("reason",),
)

SWEEPER_WEBHOOKS_TOTAL = Counter(
    "asr_sweeper_webhooks_total",
    "Total webhook delivery attempts classified by terminal/retry outcome.",
    labelnames=("status",),
)

DLQ_MESSAGES_TOTAL = Counter(
    "asr_dlq_messages_total",
    "Total DLQ messages processed by the DLQ safety consumer.",
    labelnames=("action",),
)