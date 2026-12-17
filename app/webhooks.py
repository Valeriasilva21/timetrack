"""Outgoing webhooks using a transactional outbox.

Events are written to `webhook_deliveries` inside the same transaction as the
change that caused them, so an event is never lost and never sent for a change
that rolled back. A background loop then POSTs them with an HMAC signature and
retries with exponential backoff.

Signature: header `X-Timetrack-Signature: t=<unix ts>,v1=<hex hmac-sha256>` where
the HMAC is computed with the subscription secret over `"<ts>.<raw body>"`.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import time
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import WebhookDelivery, WebhookSubscription, utcnow

logger = logging.getLogger("app.webhooks")


def sign(secret: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


async def enqueue_event(
    session: AsyncSession,
    recipients: set[uuid.UUID],
    event_type: str,
    data: dict,
) -> None:
    """Queue an event for every active subscription of the recipients. Caller commits."""
    subs = (
        await session.scalars(
            select(WebhookSubscription).where(
                WebhookSubscription.user_id.in_(recipients),
                WebhookSubscription.active.is_(True),
            )
        )
    ).all()
    event_id = str(uuid.uuid4())
    created_at = utcnow().isoformat()
    for sub in subs:
        if event_type not in (sub.events or []):
            continue
        session.add(
            WebhookDelivery(
                subscription_id=sub.id,
                event_type=event_type,
                payload={"id": event_id, "type": event_type, "created_at": created_at, "data": data},
            )
        )


def _backoff(attempts: int) -> timedelta:
    return timedelta(seconds=min(30 * 2 ** (attempts - 1), 6 * 3600))


async def dispatch_pending(
    session: AsyncSession, client: httpx.AsyncClient, settings: Settings, *, batch: int = 50
) -> int:
    """Send due deliveries once. Returns how many were attempted."""
    now = utcnow()
    rows = (
        await session.execute(
            select(WebhookDelivery, WebhookSubscription)
            .join(WebhookSubscription, WebhookSubscription.id == WebhookDelivery.subscription_id)
            .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
            .order_by(WebhookDelivery.next_attempt_at)
            .limit(batch)
            .with_for_update(of=WebhookDelivery, skip_locked=True)
        )
    ).all()

    for delivery, sub in rows:
        delivery.attempts += 1
        if not sub.active:
            delivery.status = "failed"
            delivery.last_error = "subscription inactive"
            continue
        body = json.dumps(delivery.payload, separators=(",", ":"), default=str).encode()
        ts = int(time.time())
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "timetrack-webhooks/1",
            "X-Timetrack-Event": delivery.event_type,
            "X-Timetrack-Delivery": str(delivery.id),
            "X-Timetrack-Signature": sign(sub.secret, ts, body),
        }
        error: str | None = None
        try:
            resp = await client.post(sub.url, content=body, headers=headers)
            if not 200 <= resp.status_code < 300:
                error = f"HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            error = f"{type(exc).__name__}: {exc}"[:500]

        if error is None:
            delivery.status = "succeeded"
            delivery.delivered_at = utcnow()
            delivery.last_error = None
        else:
            delivery.last_error = error
            if delivery.attempts >= settings.webhook_max_attempts:
                delivery.status = "failed"
            else:
                delivery.next_attempt_at = utcnow() + _backoff(delivery.attempts)
            logger.warning("webhook delivery %s failed: %s", delivery.id, error)

    await session.commit()
    return len(rows)


async def run_dispatcher(
    sessionmaker: async_sessionmaker[AsyncSession], settings: Settings
) -> None:
    async with httpx.AsyncClient(
        timeout=settings.webhook_timeout_seconds, follow_redirects=False
    ) as client:
        while True:
            try:
                async with sessionmaker() as session:
                    sent = await dispatch_pending(session, client, settings)
                if sent:
                    continue  # drain backlog without sleeping
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("webhook dispatcher iteration failed")
            await asyncio.sleep(settings.webhook_dispatch_interval_seconds)
