"""2-step outbox webhook delivery (no HTTP in DB TX) with HMAC, Event-Id, and IP-pinning."""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from backend.shared.config import Settings
from backend.shared.logging import get_logger
from backend.shared.models import WebhookDelivery
from backend.shared.security import (
    ResolvedWebhookTarget,
    WebhookValidationError,
    sign_webhook_payload,
    validate_and_resolve_webhook_url,
)
from backend.sweeper.metrics import SWEEPER_WEBHOOKS_TOTAL

logger = get_logger(__name__)

_WEBHOOK_CLAIM_BATCH_LIMIT = 20
_BACKOFF_BASE_SEC = 10
_BACKOFF_MAX_SEC = 600


@dataclass(frozen=True, slots=True)
class ClaimedWebhook:
    """In-memory snapshot of a claimed pending webhook delivery."""

    id: uuid.UUID
    job_id: uuid.UUID
    url: str
    payload_json: dict[str, Any]
    attempts: int


@dataclass(frozen=True, slots=True)
class DeliveryAttemptOutcome:
    """Outcome of a single out-of-transaction HTTP webhook delivery attempt."""

    delivered: bool
    permanent_failure: bool
    status_code: int | None
    error: str | None


def compute_webhook_backoff_sec(attempt_number: int) -> int:
    """Compute bounded exponential retry delay in seconds for the given 1-based attempt."""
    exponent = max(0, attempt_number - 1)
    return int(min(_BACKOFF_BASE_SEC * (2**exponent), _BACKOFF_MAX_SEC))


class WebhookDeliveryRunner:
    """Claims due webhooks in a short TX, delivers via IP-pinned HTTPS/HTTP, then records result."""

    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: async_sessionmaker[AsyncSession],
        http_client: httpx.AsyncClient | None = None,
        resolve_url_fn: Callable[..., Awaitable[ResolvedWebhookTarget]] | None = None,
    ) -> None:
        self._settings = settings
        self._session_factory = session_factory
        self._owns_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(
            follow_redirects=False,
            timeout=float(settings.webhook_timeout_sec),
        )
        self._resolve_url_fn = resolve_url_fn or validate_and_resolve_webhook_url

    async def close(self) -> None:
        """Close the internally managed HTTP client if owned."""
        if self._owns_client:
            await self._http_client.aclose()

    async def run_once(self) -> int:
        """Claim up to 20 due webhooks, deliver outside any DB transaction, and persist state."""
        claimed = await self._claim_due_deliveries()
        if not claimed:
            return 0

        for item in claimed:
            outcome = await self._deliver_outside_tx(item)
            await self._record_outcome(item, outcome)

        return len(claimed)

    async def _claim_due_deliveries(self) -> list[ClaimedWebhook]:
        """Step 1 (short TX): FOR UPDATE SKIP LOCKED + extend next_attempt_at by claim lease."""
        lease_interval = text("make_interval(secs => :lease_sec)").bindparams(
            lease_sec=self._settings.webhook_claim_lease_sec,
        )
        async with self._session_factory() as session:
            select_res = await session.execute(
                select(WebhookDelivery)
                .where(
                    WebhookDelivery.status == "pending",
                    WebhookDelivery.next_attempt_at <= func.now(),
                )
                .order_by(WebhookDelivery.next_attempt_at.asc())
                .limit(_WEBHOOK_CLAIM_BATCH_LIMIT)
                .with_for_update(skip_locked=True),
            )
            rows = list(select_res.scalars().all())
            if not rows:
                await session.rollback()
                return []

            claimed_ids = [row.id for row in rows]
            await session.execute(
                update(WebhookDelivery)
                .where(WebhookDelivery.id.in_(claimed_ids))
                .values(
                    next_attempt_at=func.now() + lease_interval,
                    updated_at=func.now(),
                ),
            )
            await session.commit()

            return [
                ClaimedWebhook(
                    id=row.id,
                    job_id=row.job_id,
                    url=row.url,
                    payload_json=dict(row.payload_json or {}),
                    attempts=int(row.attempts),
                )
                for row in rows
            ]

    async def _deliver_outside_tx(self, item: ClaimedWebhook) -> DeliveryAttemptOutcome:
        """Step 2 (outside TX): DNS/SSRF re-validation, HMAC signing, and IP-pinned HTTP POST."""
        try:
            target = await self._resolve_url_fn(
                item.url,
                allow_http=self._settings.webhook_allow_http,
            )
        except WebhookValidationError as exc:
            logger.warning(
                "webhook_ssrf_blocked",
                delivery_id=str(item.id),
                job_id=str(item.job_id),
                error=str(exc),
            )
            return DeliveryAttemptOutcome(
                delivered=False,
                permanent_failure=True,
                status_code=None,
                error=f"SSRF validation failed: {exc}",
            )

        raw_body = json.dumps(
            item.payload_json,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        _ts, signature_header = sign_webhook_payload(
            raw_body,
            self._settings.webhook_signing_secret,
        )

        headers = {
            "Content-Type": "application/json",
            "Host": target.host_header,
            "X-ASR-Event-Id": str(item.id),
            "X-ASR-Signature": signature_header,
        }
        extensions: dict[str, Any] = {}
        if target.scheme == "https":
            extensions["sni_hostname"] = target.hostname

        try:
            response = await self._http_client.post(
                target.pinned_url,
                content=raw_body,
                headers=headers,
                extensions=extensions,
            )
        except httpx.HTTPError as exc:
            return DeliveryAttemptOutcome(
                delivered=False,
                permanent_failure=False,
                status_code=None,
                error=str(exc)[:1000],
            )

        if 200 <= response.status_code < 300:
            return DeliveryAttemptOutcome(
                delivered=True,
                permanent_failure=False,
                status_code=response.status_code,
                error=None,
            )

        return DeliveryAttemptOutcome(
            delivered=False,
            permanent_failure=False,
            status_code=response.status_code,
            error=f"HTTP {response.status_code}",
        )

    async def _record_outcome(
        self,
        item: ClaimedWebhook,
        outcome: DeliveryAttemptOutcome,
    ) -> None:
        """Step 3 (short TX): persist delivered / retry-scheduled / terminal failed state."""
        new_attempts = item.attempts + 1

        async with self._session_factory() as session:
            if outcome.delivered:
                res = await session.execute(
                    update(WebhookDelivery)
                    .where(
                        WebhookDelivery.id == item.id,
                        WebhookDelivery.status == "pending",
                    )
                    .values(
                        status="delivered",
                        attempts=new_attempts,
                        last_status_code=outcome.status_code,
                        last_error=None,
                        updated_at=func.now(),
                    )
                    .returning(WebhookDelivery.id),
                )
                updated = res.scalar_one_or_none()
                await session.commit()
                if updated is not None:
                    SWEEPER_WEBHOOKS_TOTAL.labels(status="delivered").inc()
                return

            exhausted = outcome.permanent_failure or (
                new_attempts >= self._settings.webhook_max_attempts
            )
            if exhausted:
                res = await session.execute(
                    update(WebhookDelivery)
                    .where(
                        WebhookDelivery.id == item.id,
                        WebhookDelivery.status == "pending",
                    )
                    .values(
                        status="failed",
                        attempts=new_attempts,
                        last_status_code=outcome.status_code,
                        last_error=outcome.error,
                        updated_at=func.now(),
                    )
                    .returning(WebhookDelivery.id),
                )
                updated = res.scalar_one_or_none()
                await session.commit()
                if updated is not None:
                    SWEEPER_WEBHOOKS_TOTAL.labels(status="failed").inc()
                    logger.warning(
                        "webhook_delivery_failed_permanently",
                        delivery_id=str(item.id),
                        job_id=str(item.job_id),
                        attempts=new_attempts,
                        status_code=outcome.status_code,
                        error=outcome.error,
                    )
                return

            backoff_sec = compute_webhook_backoff_sec(new_attempts)
            backoff_interval = text("make_interval(secs => :backoff_sec)").bindparams(
                backoff_sec=backoff_sec,
            )
            res = await session.execute(
                update(WebhookDelivery)
                .where(
                    WebhookDelivery.id == item.id,
                    WebhookDelivery.status == "pending",
                )
                .values(
                    status="pending",
                    attempts=new_attempts,
                    next_attempt_at=func.now() + backoff_interval,
                    last_status_code=outcome.status_code,
                    last_error=outcome.error,
                    updated_at=func.now(),
                )
                .returning(WebhookDelivery.id),
            )
            updated = res.scalar_one_or_none()
            await session.commit()
            if updated is not None:
                SWEEPER_WEBHOOKS_TOTAL.labels(status="retried").inc()