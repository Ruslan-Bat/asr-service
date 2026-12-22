"""Centralized Pydantic settings for API, Worker, and Sweeper services."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and optional .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Database
    database_url: str = Field(
        default="postgresql+asyncpg://asr:asr_dev_password@localhost:5432/asr",
    )
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=20, ge=0)

    # RabbitMQ
    rabbitmq_url: str = Field(default="amqp://asr:asr_dev_password@localhost:5672/")

    # S3 / SeaweedFS
    s3_endpoint_url: str = Field(default="http://localhost:8333")
    s3_public_endpoint_url: str = Field(default="http://localhost:8333")
    s3_access_key: str = Field(default="asr_s3_access_key")
    s3_secret_key: str = Field(default="asr_s3_secret_key")
    s3_bucket: str = Field(default="asr-media")
    s3_region: str = Field(default="us-east-1")

    # Keycloak OIDC / JWT
    keycloak_issuer: str = Field(default="http://localhost/auth/realms/asr")
    keycloak_jwks_url: str = Field(
        default="http://keycloak:8080/auth/realms/asr/protocol/openid-connect/certs",
    )
    keycloak_audience: str = Field(default="asr-api")
    jwks_refresh_min_interval_sec: int = Field(default=30, ge=1)

    # Upload & media limits
    max_upload_size_bytes: int = Field(default=524_288_000, ge=1)
    multipart_overhead_bytes: int = Field(default=65_536, ge=0)
    max_concurrent_uploads: int = Field(default=16, ge=1)
    s3_multipart_chunk_size_bytes: int = Field(default=8_388_608, ge=5_242_880)
    max_audio_duration_sec: int = Field(default=7200, ge=1)
    max_initial_prompt_chars: int = Field(default=500, ge=1)
    presigned_url_ttl_sec: int = Field(default=600, ge=1)

    # Backpressure & rate limiting
    max_queue_depth: int = Field(default=200, ge=1)
    max_queued_bytes: int = Field(default=21_474_836_480, ge=1)
    backpressure_cache_ttl_sec: float = Field(default=1.0, ge=0.0)
    rate_limit_requests: int = Field(default=30, ge=1)
    rate_limit_window_sec: int = Field(default=60, ge=1)

    # Queue, retries, lease, and hang protection
    max_retries: int = Field(default=3, ge=0)
    retry_delays_sec: str = Field(default="10,30,120")
    max_lease_recoveries: int = Field(default=3, ge=1)
    rabbitmq_quorum_delivery_limit: int = Field(default=10, ge=1)
    rabbitmq_consumer_timeout_ms: int = Field(default=7_200_000, ge=60_000)
    lease_duration_sec: int = Field(default=180, ge=5)
    lease_renew_interval_sec: int = Field(default=45, ge=1)
    max_processing_sec: int = Field(default=3600, ge=10)
    dependency_outage_backoff_max_sec: int = Field(default=30, ge=1)
    dependency_outage_exit_sec: int = Field(default=300, ge=5)

    # Sweeper & PII retention
    sweeper_recovery_interval_sec: int = Field(default=30, ge=1)
    pending_stale_sec: int = Field(default=60, ge=1)
    queued_stale_sec: int = Field(default=300, ge=1)
    queued_hard_stale_sec: int = Field(default=14_400, ge=1)
    max_republish_count: int = Field(default=5, ge=1)
    sweeper_cleanup_interval_sec: int = Field(default=900, ge=1)
    sweeper_webhook_interval_sec: int = Field(default=5, ge=1)
    sweeper_orphan_scan_interval_sec: int = Field(default=3600, ge=1)
    media_retention_hours: int = Field(default=48, ge=0)
    orphan_media_age_hours: int = Field(default=24, ge=0)
    orphan_scan_lookback_days: int = Field(default=7, ge=1)
    multipart_abort_age_hours: int = Field(default=24, ge=0)
    transcript_retention_days: int = Field(default=30, ge=0)

    # Worker & FFmpeg (tuned for ~6 GB VRAM server profile)
    asr_engine: Literal["faster_whisper", "mock"] = Field(default="faster_whisper")
    asr_model_name: str = Field(default="large-v3-turbo")
    asr_compute_type: str = Field(default="int8_float16")
    asr_batch_size: int = Field(default=4, ge=1)
    asr_beam_size: int = Field(default=2, ge=1, le=10)
    asr_condition_on_previous_text: bool = Field(default=False)
    asr_cpu_threads: int = Field(default=4, ge=0)
    hf_hub_offline: bool = Field(default=False)
    mock_exit_on_oom: bool = Field(default=True)
    ffprobe_timeout_sec: int = Field(default=30, ge=1)
    ffmpeg_timeout_sec: int = Field(default=300, ge=1)
    worker_tmp_size: str = Field(default="2g")

    # Security, webhooks & CORS
    webhook_signing_secret: str = Field(default="change_me_to_a_strong_random_webhook_secret")
    webhook_allow_http: bool = Field(default=False)
    webhook_max_attempts: int = Field(default=5, ge=1)
    webhook_timeout_sec: int = Field(default=10, ge=1)
    webhook_claim_lease_sec: int = Field(default=60, ge=5)
    cors_origins: str = Field(default="http://localhost:5173,http://localhost")

    # Runtime & observability
    log_level: str = Field(default="INFO")
    api_host: str = Field(default="0.0.0.0")  # noqa: S104
    api_port: int = Field(default=8000, ge=1, le=65535)
    worker_metrics_port: int = Field(default=8001, ge=1, le=65535)
    sweeper_metrics_port: int = Field(default=8002, ge=1, le=65535)

    @field_validator("retry_delays_sec")
    @classmethod
    def _validate_retry_delays_sec(cls, value: str) -> str:
        parts = [item.strip() for item in value.split(",") if item.strip()]
        if not parts:
            msg = "RETRY_DELAYS_SEC must contain at least one positive integer"
            raise ValueError(msg)
        for item in parts:
            parsed = int(item)
            if parsed <= 0:
                msg = f"Retry delay must be positive, got {parsed}"
                raise ValueError(msg)
        return ",".join(parts)

    @property
    def retry_delays_list(self) -> list[int]:
        """Return parsed positive retry delays in seconds."""
        return [int(item.strip()) for item in self.retry_delays_sec.split(",") if item.strip()]

    @property
    def cors_origins_list(self) -> list[str]:
        """Return parsed CORS origins."""
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    def retry_delay_for_attempt(self, next_retry_number: int) -> int:
        """Select delay bucket for the given 1-based retry number."""
        delays = self.retry_delays_list
        idx = min(max(next_retry_number - 1, 0), len(delays) - 1)
        return delays[idx]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton Settings instance."""
    return Settings()