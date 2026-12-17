"""Authentication.

Two ways in:
  * `Authorization: Bearer <jwt>` — an access token issued by Supabase Auth.
    Verified against the project's JWKS (asymmetric signing keys) or, if
    configured, the legacy HS256 secret.
  * `X-API-Key: tt_...` — a personal key for server-to-server integrations
    (task manager, ticketing system). Only its SHA-256 hash is stored.

Authorization decisions use only `sub`; user-editable `user_metadata` is never trusted.
"""

import asyncio
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Annotated, Literal

import jwt
from fastapi import Depends, Security
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db import get_session
from app.errors import Unauthorized
from app.models import ApiKey, utcnow

API_KEY_PREFIX = "tt_"
_jwks_clients: dict[str, jwt.PyJWKClient] = {}


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    email: str | None
    auth_method: Literal["jwt", "api_key"]


# --------------------------------------------------------------------------- JWT
def _jwks_client(url: str) -> jwt.PyJWKClient:
    client = _jwks_clients.get(url)
    if client is None:
        client = jwt.PyJWKClient(url, cache_keys=True, lifespan=600, timeout=5)
        _jwks_clients[url] = client
    return client


async def verify_jwt(token: str, settings: Settings) -> dict:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise Unauthorized("Malformed token") from exc

    alg = header.get("alg")
    options = {"require": ["exp", "sub", "aud"]}
    try:
        if alg == "HS256":
            if not settings.supabase_jwt_secret:
                raise Unauthorized("HS256 tokens are not accepted")
            key = settings.supabase_jwt_secret
            algorithms = ["HS256"]
        elif alg in ("RS256", "ES256", "EdDSA"):
            if not settings.jwks_url:
                raise Unauthorized("Asymmetric tokens are not configured")
            client = _jwks_client(settings.jwks_url)
            signing_key = await asyncio.to_thread(client.get_signing_key_from_jwt, token)
            key = signing_key.key
            algorithms = [alg]
        else:
            raise Unauthorized("Unsupported token algorithm")
        return jwt.decode(
            token,
            key,
            algorithms=algorithms,
            audience=settings.supabase_jwt_audience,
            options=options,
            leeway=timedelta(seconds=30),
        )
    except jwt.ExpiredSignatureError as exc:
        raise Unauthorized("Token expired", code="token_expired") from exc
    except jwt.PyJWTError as exc:
        raise Unauthorized("Invalid token") from exc


# --------------------------------------------------------------------------- API keys
def generate_api_key() -> tuple[str, str, str]:
    """Return (plaintext, prefix, sha256 hash)."""
    prefix = secrets.token_hex(4)
    plaintext = f"{API_KEY_PREFIX}{prefix}_{secrets.token_urlsafe(32)}"
    return plaintext, f"{API_KEY_PREFIX}{prefix}", hash_api_key(plaintext)


def hash_api_key(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


async def _user_from_api_key(raw: str, session: AsyncSession) -> CurrentUser:
    if not raw.startswith(API_KEY_PREFIX):
        raise Unauthorized("Invalid API key")
    key_hash = hash_api_key(raw)
    api_key = await session.scalar(
        select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.revoked_at.is_(None))
    )
    if api_key is None or not secrets.compare_digest(api_key.key_hash, key_hash):
        raise Unauthorized("Invalid API key")
    now = utcnow()
    if api_key.last_used_at is None or now - api_key.last_used_at > timedelta(minutes=5):
        await session.execute(
            update(ApiKey).where(ApiKey.id == api_key.id).values(last_used_at=now)
        )
        await session.commit()
    return CurrentUser(id=api_key.user_id, email=None, auth_method="api_key")


# --------------------------------------------------------------------------- dependency
# Declared as security schemes so /docs shows an "Authorize" button.
# auto_error=False: missing credentials are reported with our own error envelope.
_bearer = HTTPBearer(auto_error=False, description="Access token de Supabase Auth")
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="API key de integración (tt_...)")


async def get_current_user(
    session: Annotated[AsyncSession, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
    bearer: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
    api_key: Annotated[str | None, Security(_api_key_header)],
) -> CurrentUser:
    if api_key:
        return await _user_from_api_key(api_key.strip(), session)

    if bearer is None or not bearer.credentials:
        raise Unauthorized("Missing credentials")

    claims = await verify_jwt(bearer.credentials.strip(), settings)
    try:
        user_id = uuid.UUID(str(claims["sub"]))
    except (KeyError, ValueError) as exc:
        raise Unauthorized("Invalid token subject") from exc
    return CurrentUser(id=user_id, email=claims.get("email"), auth_method="jwt")


def require_jwt(user: Annotated[CurrentUser, Depends(get_current_user)]) -> CurrentUser:
    """For sensitive operations (managing keys/webhooks): an API key cannot mint more keys."""
    if user.auth_method != "jwt":
        raise Unauthorized("This operation requires a user session token")
    return user


CurrentUserDep = Annotated[CurrentUser, Depends(get_current_user)]
JwtUserDep = Annotated[CurrentUser, Depends(require_jwt)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
