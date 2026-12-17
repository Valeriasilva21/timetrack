import os
import time
import uuid

import httpx
import jwt
import pytest

TEST_SECRET = "test-secret-that-is-long-enough-for-hs256-signing"

os.environ.update(
    DATABASE_URL="sqlite+aiosqlite:///:memory:",
    SUPABASE_JWT_SECRET=TEST_SECRET,
    SUPABASE_URL="",
    ENVIRONMENT="test",
    WEBHOOK_DISPATCHER_ENABLED="false",
    WEBHOOK_ALLOW_HTTP="true",
)

from app import db  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.models import Base  # noqa: E402


def make_token(user_id: uuid.UUID, *, exp_in: int = 3600, aud: str = "authenticated", secret: str = TEST_SECRET) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": str(user_id), "aud": aud, "exp": now + exp_in, "iat": now, "email": f"{user_id.hex[:6]}@example.com", "role": "authenticated"},
        secret,
        algorithm="HS256",
    )


class User:
    def __init__(self, client: httpx.AsyncClient):
        self.id = uuid.uuid4()
        self.client = client
        self.headers = {"Authorization": f"Bearer {make_token(self.id)}"}

    async def get(self, url, **kw):
        return await self.client.get(url, headers=self.headers, **kw)

    async def post(self, url, **kw):
        return await self.client.post(url, headers=self.headers, **kw)

    async def patch(self, url, **kw):
        return await self.client.patch(url, headers=self.headers, **kw)

    async def delete(self, url, **kw):
        return await self.client.delete(url, headers=self.headers, **kw)


@pytest.fixture
async def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'test.db'}")
    get_settings.cache_clear()
    settings = get_settings()
    engine = db.init_engine(settings)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    app = create_app(settings)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    await db.dispose_engine()
    get_settings.cache_clear()


@pytest.fixture
def alice(client):
    return User(client)


@pytest.fixture
def bob(client):
    return User(client)
