"""Support endpoints for the web interface in /static.

* GET  /v1/public-config  tells the UI how to sign in (Supabase or demo).
* POST /v1/demo/token     issues a test token. Exists ONLY when DEMO_MODE=true
                          outside production, and only for the fixed demo users.
"""

import time
import uuid
from typing import Literal

import jwt
from fastapi import APIRouter
from pydantic import BaseModel

from app.config import Settings

DEMO_USERS = {
    "demo": (uuid.UUID("00000000-0000-4000-8000-00000000d3e0"), "demo@example.com", "Usuario demo"),
    "teammate": (uuid.UUID("00000000-0000-4000-8000-0000000b0b00"), "equipo@example.com", "Compañero de equipo"),
}


class PublicConfig(BaseModel):
    auth_mode: Literal["demo", "supabase", "none"]
    supabase_url: str | None = None
    supabase_publishable_key: str | None = None
    demo_users: list[dict] = []


class DemoLogin(BaseModel):
    user: Literal["demo", "teammate"] = "demo"


class DemoToken(BaseModel):
    access_token: str
    user_id: uuid.UUID
    email: str
    name: str


def demo_enabled(settings: Settings) -> bool:
    return settings.demo_mode and settings.environment != "production" and bool(settings.supabase_jwt_secret)


def build_router(settings: Settings) -> APIRouter:
    router = APIRouter(tags=["ui"])

    @router.get("/v1/public-config", response_model=PublicConfig)
    async def public_config():
        if demo_enabled(settings):
            return PublicConfig(
                auth_mode="demo",
                demo_users=[{"key": k, "email": e, "name": n} for k, (_, e, n) in DEMO_USERS.items()],
            )
        if settings.supabase_url and settings.supabase_publishable_key:
            return PublicConfig(
                auth_mode="supabase",
                supabase_url=settings.supabase_url,
                supabase_publishable_key=settings.supabase_publishable_key,
            )
        return PublicConfig(auth_mode="none")

    if demo_enabled(settings):

        @router.post("/v1/demo/token", response_model=DemoToken)
        async def demo_token(body: DemoLogin):
            user_id, email, name = DEMO_USERS[body.user]
            now = int(time.time())
            token = jwt.encode(
                {"sub": str(user_id), "aud": settings.supabase_jwt_audience, "role": "authenticated",
                 "email": email, "iat": now, "exp": now + 12 * 3600},
                settings.supabase_jwt_secret,
                algorithm="HS256",
            )
            return DemoToken(access_token=token, user_id=user_id, email=email, name=name)

    return router
