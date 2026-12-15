"""Prometheus metrics for the GPU worker service (:8001/metrics)."""

from __future__ import annotations

from prometheus_client import Counter, Histogram

JOBS_PROCESSED_TOTAL = Counter(
    "asr_jobs_processed_total",
    "Total ASR jobs handled by the worker.",
    labelnames=("status", "error_code"),
)

INFERENCE_DURATION_SECONDS = Histogram(
    "asr_inference_duration_seconds",
    "Wall-clock duration of ASR inference in seconds.",
    buckets=(0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1800.0),
)

AUDIO_DURATION_SECONDS = Histogram(
    "asr_audio_duration_seconds",
    "Duration of processed audio streams in seconds.",
    buckets=(1.0, 5.0, 15.0, 30.0, 60.0, 300.0, 600.0, 1800.0, 3600.0, 7200.0),
)

RTF_RATIO = Histogram(
    "asr_rtf_ratio",
    "Real-Time Factor (inference_duration / audio_duration).",
    buckets=(0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0),
)

LEASE_LOST_TOTAL = Counter(
    "asr_lease_lost_total",
    "Total times a worker lost its DB lease mid-job.",
)

OOM_RESTARTS_TOTAL = Counter(
    "asr_oom_restarts_total",
    "Total CUDA OOM events handled by the worker.",
)

DEPENDENCY_OUTAGE_PAUSES_TOTAL = Counter(
    "asr_dependency_outage_pauses_total",
    "Total backoff pause cycles due to PostgreSQL or S3 outages.",
    labelnames=("dependency",),
)