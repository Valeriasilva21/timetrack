from functools import lru_cache
from typing import Literal

import base64
import json

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Timetrack API"
    environment: Literal["development", "test", "production"] = "development"

    database_url: str
    # "transaction" for Supabase's pooler on port 6543 (disables prepared
    # statement caching, which that pooler does not support), "session" or
    # "direct" otherwise.
    db_pooler_mode: Literal["transaction", "session", "direct"] = "transaction"
    db_echo: bool = False
    # Postgres schema that holds the tables (see supabase/migrations). Ignored on SQLite.
    db_schema: str = Field(default="timetrack", pattern=r"^[a-z_][a-z0-9_]{0,62}$")

    # Supabase Auth
    supabase_url: str | None = None
    supabase_jwt_secret: str | None = None  # legacy HS256 secret, optional
    supabase_jwt_audience: str = "authenticated"
    # Publishable (anon) key: safe to send to the browser so the UI can sign in.
    # NEVER put the service_role / secret key here.
    supabase_publishable_key: str | None = None

    # Local demo only: lets the UI obtain test tokens without Supabase. Ignored in production.
    demo_mode: bool = False

    cors_origins: list[str] = Field(default_factory=list)

    # Webhooks
    webhook_dispatcher_enabled: bool = True
    webhook_dispatch_interval_seconds: float = 5.0
    webhook_max_attempts: int = 8
    webhook_timeout_seconds: float = 10.0
    webhook_allow_http: bool = False

    max_page_size: int = 200

    @field_validator("database_url")
    @classmethod
    def _async_driver(cls, v: str) -> str:
        # Accept the URL exactly as Supabase shows it (postgres:// or postgresql://).
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+asyncpg://" + v[len(prefix):]
        return v

    @model_validator(mode="after")
    def _production_safety(self):
        if self.environment != "production":
            return self
        problems = []
        if not self.database_url.startswith("postgresql+asyncpg://"):
            problems.append("DATABASE_URL must point to Postgres")
        if not (self.supabase_url or self.supabase_jwt_secret):
            problems.append("SUPABASE_URL (or SUPABASE_JWT_SECRET) is required to verify logins")
        if self.supabase_url and not self.supabase_url.startswith("https://"):
            problems.append("SUPABASE_URL must use https")
        if self.webhook_allow_http:
            problems.append("WEBHOOK_ALLOW_HTTP must be false in production")
        if _is_secret_key(self.supabase_publishable_key):
            problems.append(
                "SUPABASE_PUBLISHABLE_KEY looks like a secret/service_role key; "
                "it is sent to browsers, use the publishable (anon) key"
            )
        if problems:
            raise ValueError("Unsafe production configuration: " + "; ".join(problems))
        return self

    @property
    def jwks_url(self) -> str | None:
        if not self.supabase_url:
            return None
        return self.supabase_url.rstrip("/") + "/auth/v1/.well-known/jwks.json"


def _is_secret_key(key: str | None) -> bool:
    if not key:
        return False
    if key.startswith("sb_secret_"):
        return True
    parts = key.split(".")
    if len(parts) == 3:  # legacy JWT-style key: inspect its role claim
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
            return payload.get("role") == "service_role"
        except ValueError:
            return False
    return False


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
