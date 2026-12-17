"""Account-level endpoints: identity, API keys and webhook subscriptions."""

import ipaddress
import secrets
import uuid
from typing import Annotated

from fastapi import APIRouter, Query, status
from pydantic import HttpUrl
from sqlalchemy import select

from app.auth import CurrentUserDep, JwtUserDep, SessionDep, generate_api_key
from app.config import get_settings
from app.errors import NotFound, Unprocessable
from app.models import ApiKey, WebhookDelivery, WebhookSubscription, utcnow
from app.schemas import (
    ApiKeyCreate,
    ApiKeyCreated,
    ApiKeyOut,
    Me,
    WebhookCreate,
    WebhookCreated,
    WebhookDeliveryOut,
    WebhookOut,
    WebhookUpdate,
)

router = APIRouter(tags=["account"])


@router.get("/v1/me", response_model=Me)
async def me(user: CurrentUserDep):
    return Me(user_id=user.id, email=user.email, auth_method=user.auth_method)


# --------------------------------------------------------------------------- API keys
@router.get("/v1/api-keys", response_model=list[ApiKeyOut])
async def list_api_keys(user: JwtUserDep, session: SessionDep):
    rows = await session.scalars(
        select(ApiKey).where(ApiKey.user_id == user.id).order_by(ApiKey.created_at.desc())
    )
    return rows.all()


@router.post("/v1/api-keys", response_model=ApiKeyCreated, status_code=status.HTTP_201_CREATED)
async def create_api_key(body: ApiKeyCreate, user: JwtUserDep, session: SessionDep):
    plaintext, prefix, key_hash = generate_api_key()
    key = ApiKey(user_id=user.id, name=body.name, prefix=prefix, key_hash=key_hash)
    session.add(key)
    await session.commit()
    return ApiKeyCreated(**ApiKeyOut.model_validate(key).model_dump(), key=plaintext)


@router.delete("/v1/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_api_key(key_id: uuid.UUID, user: JwtUserDep, session: SessionDep):
    key = await session.get(ApiKey, key_id)
    if key is None or key.user_id != user.id:
        raise NotFound("API key not found")
    if key.revoked_at is None:
        key.revoked_at = utcnow()
        await session.commit()


# --------------------------------------------------------------------------- webhooks
def _validate_target(url: HttpUrl) -> str:
    """Basic SSRF guard: https only (unless allowed), and no literal private IPs."""
    settings = get_settings()
    if url.scheme != "https" and not (settings.webhook_allow_http and url.scheme == "http"):
        raise Unprocessable("Webhook URL must use https")
    host = url.host or ""
    if host in ("localhost",) and not settings.webhook_allow_http:
        raise Unprocessable("Webhook URL cannot point to localhost")
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        ip = None
    if ip is not None and (ip.is_private or ip.is_loopback or ip.is_link_local) and not settings.webhook_allow_http:
        raise Unprocessable("Webhook URL cannot point to a private address")
    return str(url)


async def _own_webhook(session, webhook_id: uuid.UUID, user_id: uuid.UUID) -> WebhookSubscription:
    sub = await session.get(WebhookSubscription, webhook_id)
    if sub is None or sub.user_id != user_id:
        raise NotFound("Webhook not found")
    return sub


@router.get("/v1/webhooks", response_model=list[WebhookOut], tags=["webhooks"])
async def list_webhooks(user: JwtUserDep, session: SessionDep):
    rows = await session.scalars(
        select(WebhookSubscription)
        .where(WebhookSubscription.user_id == user.id)
        .order_by(WebhookSubscription.created_at.desc())
    )
    return rows.all()


@router.post(
    "/v1/webhooks", response_model=WebhookCreated, status_code=status.HTTP_201_CREATED, tags=["webhooks"]
)
async def create_webhook(body: WebhookCreate, user: JwtUserDep, session: SessionDep):
    sub = WebhookSubscription(
        user_id=user.id,
        url=_validate_target(body.url),
        secret="whsec_" + secrets.token_urlsafe(32),
        events=sorted(set(body.events)),
    )
    session.add(sub)
    await session.commit()
    return WebhookCreated(**WebhookOut.model_validate(sub).model_dump(), secret=sub.secret)


@router.patch("/v1/webhooks/{webhook_id}", response_model=WebhookOut, tags=["webhooks"])
async def update_webhook(
    webhook_id: uuid.UUID, body: WebhookUpdate, user: JwtUserDep, session: SessionDep
):
    sub = await _own_webhook(session, webhook_id, user.id)
    if body.url is not None:
        sub.url = _validate_target(body.url)
    if body.events is not None:
        sub.events = sorted(set(body.events))
    if body.active is not None:
        sub.active = body.active
    await session.commit()
    return sub


@router.delete("/v1/webhooks/{webhook_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["webhooks"])
async def delete_webhook(webhook_id: uuid.UUID, user: JwtUserDep, session: SessionDep):
    sub = await _own_webhook(session, webhook_id, user.id)
    await session.delete(sub)
    await session.commit()


@router.get(
    "/v1/webhooks/{webhook_id}/deliveries", response_model=list[WebhookDeliveryOut], tags=["webhooks"]
)
async def list_deliveries(
    webhook_id: uuid.UUID,
    user: JwtUserDep,
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
):
    await _own_webhook(session, webhook_id, user.id)
    rows = await session.scalars(
        select(WebhookDelivery)
        .where(WebhookDelivery.subscription_id == webhook_id)
        .order_by(WebhookDelivery.created_at.desc())
        .limit(limit)
    )
    return rows.all()


@router.post(
    "/v1/webhooks/{webhook_id}/deliveries/{delivery_id}/retry",
    response_model=WebhookDeliveryOut,
    tags=["webhooks"],
)
async def retry_delivery(
    webhook_id: uuid.UUID, delivery_id: uuid.UUID, user: JwtUserDep, session: SessionDep
):
    await _own_webhook(session, webhook_id, user.id)
    delivery = await session.get(WebhookDelivery, delivery_id)
    if delivery is None or delivery.subscription_id != webhook_id:
        raise NotFound("Delivery not found")
    delivery.status = "pending"
    delivery.next_attempt_at = utcnow()
    delivery.attempts = 0
    await session.commit()
    return delivery
