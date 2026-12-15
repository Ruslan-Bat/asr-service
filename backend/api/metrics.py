"""Prometheus metrics for the API service."""

from __future__ import annotations

from prometheus_client import Counter, Gauge

HTTP_REQUESTS_TOTAL = Counter(
    "asr_http_requests_total",
    "Total HTTP requests handled by the API service.",
    labelnames=("method", "route", "status"),
)

UPLOAD_BYTES_TOTAL = Counter(
    "asr_upload_bytes_total",
    "Total raw upload bytes streamed through the API.",
)

INFLIGHT_UPLOADS = Gauge(
    "asr_inflight_uploads",
    "Current number of active streaming uploads on this API replica.",
)

INFLIGHT_UPLOAD_BYTES = Gauge(
    "asr_inflight_upload_bytes",
    "Current bytes accumulated by in-flight uploads on this API replica.",
)

BACKPRESSURE_REJECTIONS_TOTAL = Counter(
    "asr_backpressure_rejections_total",
    "Total upload requests rejected by backpressure guards.",
    labelnames=("reason",),
)

RATE_LIMIT_REJECTIONS_TOTAL = Counter(
    "asr_rate_limit_rejections_total",
    "Total requests rejected by PostgreSQL rate limiting.",
)