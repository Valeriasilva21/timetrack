import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx

from app import db
from app.config import get_settings
from app.webhooks import dispatch_pending
from tests.conftest import make_token

NOW = datetime.now(UTC).replace(microsecond=0)


def iso(dt: datetime) -> str:
    return dt.isoformat()


async def make_project(user, name="Cliente ACME"):
    r = await user.post("/v1/projects", json={"name": name, "color": "#3366ff"})
    assert r.status_code == 201, r.text
    return r.json()


async def log(user, project_id, start, minutes, **extra):
    return await user.post(
        "/v1/time-entries",
        json={"project_id": project_id, "started_at": iso(start), "ended_at": iso(start + timedelta(minutes=minutes)), **extra},
    )


# --------------------------------------------------------------------------- auth
async def test_requires_auth(client):
    r = await client.get("/v1/projects")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert r.headers["x-request-id"]


async def test_rejects_bad_tokens(client):
    uid = uuid.uuid4()
    for token in (make_token(uid, exp_in=-120), make_token(uid, aud="anon"), make_token(uid, secret="x" * 40), "garbage"):
        r = await client.get("/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401, token


async def test_me(alice):
    r = await alice.get("/v1/me")
    assert r.status_code == 200
    assert r.json()["user_id"] == str(alice.id)
    assert r.json()["auth_method"] == "jwt"


# --------------------------------------------------------------------------- projects
async def test_project_crud_and_isolation(alice, bob):
    p = await make_project(alice)
    assert p["role"] == "owner"
    assert (await alice.get("/v1/projects")).json()["total"] == 1
    # Bob can't see it at all.
    assert (await bob.get(f"/v1/projects/{p['id']}")).status_code == 404
    assert (await bob.get("/v1/projects")).json()["total"] == 0

    r = await alice.patch(f"/v1/projects/{p['id']}", json={"archived": True})
    assert r.json()["archived"] is True
    assert (await alice.get("/v1/projects")).json()["total"] == 0
    assert (await alice.get("/v1/projects?include_archived=true")).json()["total"] == 1


async def test_members(alice, bob):
    p = await make_project(alice)
    r = await alice.post(f"/v1/projects/{p['id']}/members", json={"user_id": str(bob.id)})
    assert r.status_code == 201
    assert (await bob.get(f"/v1/projects/{p['id']}")).json()["role"] == "member"
    # Members can't manage the project.
    assert (await bob.patch(f"/v1/projects/{p['id']}", json={"name": "x"})).status_code == 403
    # Bob can log time on it.
    assert (await log(bob, p["id"], NOW - timedelta(hours=2), 30)).status_code == 201


async def test_validation_envelope(alice):
    r = await alice.post("/v1/projects", json={"name": "", "unknown": 1})
    assert r.status_code == 422
    body = r.json()["error"]
    assert body["code"] == "validation_error" and body["details"]


# --------------------------------------------------------------------------- time entries
async def test_manual_entry_and_overlap(alice):
    p = await make_project(alice)
    start = NOW - timedelta(hours=3)
    r = await log(alice, p["id"], start, 60, description="Reunión", billable=True)
    assert r.status_code == 201, r.text
    e = r.json()
    assert e["duration_seconds"] == 3600 and not e["is_running"]

    r = await log(alice, p["id"], start + timedelta(minutes=30), 60)
    assert r.status_code == 409 and r.json()["error"]["code"] == "time_overlap"
    # Adjacent is fine.
    assert (await log(alice, p["id"], start + timedelta(minutes=60), 30)).status_code == 201


async def test_entry_validation(alice):
    p = await make_project(alice)
    r = await alice.post("/v1/time-entries", json={"project_id": p["id"], "started_at": iso(NOW), "ended_at": iso(NOW - timedelta(minutes=1))})
    assert r.status_code == 422
    r = await alice.post("/v1/time-entries", json={"project_id": p["id"], "started_at": "2026-01-01T10:00:00", "ended_at": "2026-01-01T11:00:00"})
    assert r.status_code == 422  # naive datetimes rejected
    assert (await log(alice, p["id"], NOW + timedelta(hours=1), 30)).status_code == 422  # future


async def test_cannot_log_to_foreign_or_archived_project(alice, bob):
    p = await make_project(alice)
    assert (await log(bob, p["id"], NOW - timedelta(hours=1), 10)).status_code == 404
    await alice.patch(f"/v1/projects/{p['id']}", json={"archived": True})
    r = await log(alice, p["id"], NOW - timedelta(hours=1), 10)
    assert r.status_code == 409 and r.json()["error"]["code"] == "project_archived"


async def test_update_and_delete_entry(alice, bob):
    p = await make_project(alice)
    e = (await log(alice, p["id"], NOW - timedelta(hours=2), 30)).json()
    r = await alice.patch(f"/v1/time-entries/{e['id']}", json={"ended_at": iso(NOW - timedelta(hours=1))})
    assert r.status_code == 200 and r.json()["duration_seconds"] == 3600
    assert (await bob.patch(f"/v1/time-entries/{e['id']}", json={"billable": True})).status_code == 404
    assert (await alice.delete(f"/v1/time-entries/{e['id']}")).status_code == 204
    assert (await alice.get(f"/v1/time-entries/{e['id']}")).status_code == 404


async def test_project_owner_sees_team_entries(alice, bob):
    p = await make_project(alice)
    await alice.post(f"/v1/projects/{p['id']}/members", json={"user_id": str(bob.id)})
    e = (await log(bob, p["id"], NOW - timedelta(hours=2), 30)).json()
    assert (await alice.get(f"/v1/time-entries/{e['id']}")).status_code == 200
    assert (await alice.patch(f"/v1/time-entries/{e['id']}", json={"billable": True})).status_code == 403
    r = await alice.get(f"/v1/time-entries?project_id={p['id']}&all_users=true")
    assert r.json()["total"] == 1
    # Bob is a member, not the owner: he cannot list the whole team.
    assert (await bob.get(f"/v1/time-entries?project_id={p['id']}&all_users=true")).status_code == 403


# --------------------------------------------------------------------------- timer
async def test_timer_flow(alice):
    p = await make_project(alice)
    assert (await alice.get("/v1/timer")).json() is None
    r = await alice.post("/v1/timer/start", json={"project_id": p["id"], "started_at": iso(NOW - timedelta(minutes=45))})
    assert r.status_code == 201 and r.json()["is_running"]
    r = await alice.post("/v1/timer/start", json={"project_id": p["id"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "timer_running"
    # Manual entries can't overlap the running timer.
    assert (await log(alice, p["id"], NOW - timedelta(minutes=30), 10)).status_code == 409
    assert (await alice.get("/v1/timer")).json()["is_running"]
    r = await alice.post("/v1/timer/stop", json={"ended_at": iso(NOW - timedelta(minutes=15))})
    assert r.status_code == 200 and r.json()["duration_seconds"] == 30 * 60
    assert (await alice.post("/v1/timer/stop")).status_code == 404


# --------------------------------------------------------------------------- integrations
async def test_external_refs_and_lookup(alice, bob):
    p = await make_project(alice)
    await alice.post(f"/v1/projects/{p['id']}/members", json={"user_id": str(bob.id)})
    ticket = {"provider": "helpdesk", "kind": "ticket", "external_id": "TCK-42", "title": "Impresora caída", "url": "https://help.example.com/t/42"}
    e1 = (await log(alice, p["id"], NOW - timedelta(hours=5), 60, external_refs=[ticket], billable=True)).json()
    assert e1["external_refs"][0]["external_id"] == "TCK-42"
    e2 = (await log(bob, p["id"], NOW - timedelta(hours=4), 30)).json()
    r = await bob.post(f"/v1/time-entries/{e2['id']}/external-refs", json=ticket)
    assert r.status_code == 201
    assert (await bob.post(f"/v1/time-entries/{e2['id']}/external-refs", json=ticket)).status_code == 409

    # Owner sees the whole team's time on the ticket.
    s = (await alice.get("/v1/external/helpdesk/ticket/TCK-42/time")).json()
    assert s["total_seconds"] == 5400 and s["billable_seconds"] == 3600 and s["entries"] == 2
    assert len(s["by_user"]) == 2
    # Bob only sees his own.
    assert (await bob.get("/v1/external/helpdesk/ticket/TCK-42/time")).json()["total_seconds"] == 1800

    r = await alice.get("/v1/time-entries?provider=helpdesk&external_id=TCK-42")
    assert r.json()["total"] == 1


async def test_reports(alice):
    p1 = await make_project(alice, "Alpha")
    p2 = await make_project(alice, "Beta")
    base = (NOW - timedelta(days=2)).replace(hour=9, minute=0, second=0)
    await log(alice, p1["id"], base, 120, billable=True, external_refs=[{"provider": "tasks", "kind": "task", "external_id": "T-1"}])
    await log(alice, p2["id"], base + timedelta(hours=3), 60)
    await log(alice, p1["id"], base + timedelta(days=1), 30)
    q = f"from={(base - timedelta(days=1)).date()}&to={NOW.date()}"

    r = (await alice.get(f"/v1/reports/summary?{q}&group_by=project")).json()
    assert r["total_seconds"] == 210 * 60 and r["billable_seconds"] == 120 * 60
    assert [row["label"] for row in r["rows"]] == ["Alpha", "Beta"]

    r = (await alice.get(f"/v1/reports/summary?{q}&group_by=day")).json()
    assert [row["total_seconds"] for row in r["rows"]] == [180 * 60, 30 * 60]

    r = (await alice.get(f"/v1/reports/summary?{q}&group_by=external_ref")).json()
    keys = {row["key"]: row["total_seconds"] for row in r["rows"]}
    assert keys == {"tasks:task:T-1": 7200, "unlinked": 5400}

    assert (await alice.get(f"/v1/reports/summary?from={NOW.date()}&to={(NOW - timedelta(days=1)).date()}")).status_code == 422


async def test_api_keys(client, alice):
    r = await alice.post("/v1/api-keys", json={"name": "Tiquera"})
    assert r.status_code == 201
    key = r.json()["key"]
    api = {"X-API-Key": key}
    me = (await client.get("/v1/me", headers=api)).json()
    assert me["user_id"] == str(alice.id) and me["auth_method"] == "api_key"
    # A key can't manage keys.
    assert (await client.post("/v1/api-keys", json={"name": "x"}, headers=api)).status_code == 401
    assert "key" not in (await alice.get("/v1/api-keys")).json()[0]
    await alice.delete(f"/v1/api-keys/{r.json()['id']}")
    assert (await client.get("/v1/me", headers=api)).status_code == 401


async def test_webhooks_outbox_and_signature(alice):
    r = await alice.post("/v1/webhooks", json={"url": "https://hooks.example.com/tt", "events": ["time_entry.created", "timer.stopped"]})
    assert r.status_code == 201
    hook = r.json()
    secret = hook["secret"]

    p = await make_project(alice)
    await log(alice, p["id"], NOW - timedelta(hours=1), 15)
    await alice.post("/v1/timer/start", json={"project_id": p["id"], "started_at": iso(NOW - timedelta(minutes=10))})  # not subscribed
    await alice.post("/v1/timer/stop")

    received = []

    def handler(request: httpx.Request):
        received.append(request)
        return httpx.Response(200)

    async with db.get_sessionmaker()() as session, httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        assert await dispatch_pending(session, http, get_settings()) == 2

    assert [rq.headers["x-timetrack-event"] for rq in received] == ["time_entry.created", "timer.stopped"]
    rq = received[0]
    ts, v1 = (part.split("=", 1)[1] for part in rq.headers["x-timetrack-signature"].split(","))
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + rq.content, hashlib.sha256).hexdigest()
    assert hmac.compare_digest(v1, expected)
    assert json.loads(rq.content)["data"]["project_id"] == p["id"]

    deliveries = (await alice.get(f"/v1/webhooks/{hook['id']}/deliveries")).json()
    assert {d["status"] for d in deliveries} == {"succeeded"}


async def test_webhook_retry_on_failure(alice):
    await alice.post("/v1/webhooks", json={"url": "https://hooks.example.com/tt", "events": ["time_entry.created"]})
    p = await make_project(alice)
    await log(alice, p["id"], NOW - timedelta(hours=1), 15)
    async with db.get_sessionmaker()() as session, httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as http:
        await dispatch_pending(session, http, get_settings())
        # Backed off: nothing due right now.
        assert await dispatch_pending(session, http, get_settings()) == 0
    hooks = (await alice.get("/v1/webhooks")).json()
    d = (await alice.get(f"/v1/webhooks/{hooks[0]['id']}/deliveries")).json()[0]
    assert d["status"] == "pending" and d["attempts"] == 1 and d["last_error"] == "HTTP 503"


async def test_webhook_url_guard(alice, monkeypatch):
    monkeypatch.setattr(get_settings(), "webhook_allow_http", False)
    for url in ("http://example.com/x", "https://127.0.0.1/x", "https://10.0.0.5/x", "https://localhost/x"):
        r = await alice.post("/v1/webhooks", json={"url": url, "events": ["timer.started"]})
        assert r.status_code == 422, url


async def test_health(client):
    assert (await client.get("/health")).json() == {"status": "ok"}
    assert (await client.get("/health/ready")).json() == {"status": "ready"}


async def test_ui_served_and_demo_disabled_by_default(client):
    r = await client.get("/")
    assert r.status_code == 200 and "Timetrack" in r.text
    assert (await client.get("/v1/public-config")).json()["auth_mode"] == "none"
    assert (await client.post("/v1/demo/token", json={"user": "demo"})).status_code in (404, 405)


async def test_demo_login(tmp_path, monkeypatch):
    from app.main import create_app

    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'd.db'}")
    monkeypatch.setenv("DEMO_MODE", "true")
    get_settings.cache_clear()
    settings = get_settings()
    db.init_engine(settings)
    app = create_app(settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/v1/public-config")).json()["auth_mode"] == "demo"
        tok = (await c.post("/v1/demo/token", json={"user": "teammate"})).json()["access_token"]
        me = (await c.get("/v1/me", headers={"Authorization": f"Bearer {tok}"})).json()
        assert me["email"] == "equipo@example.com"
    # Never in production, even if the flag is set.
    from app.config import Settings
    from app.routers.ui import demo_enabled

    prod = Settings(environment="production", database_url="postgresql://u:p@h/db",
                    supabase_url="https://x.supabase.co", demo_mode=True, webhook_allow_http=False)
    assert demo_enabled(prod) is False
    await db.dispose_engine()
    get_settings.cache_clear()


def test_production_config_guards(monkeypatch):
    import jwt as pyjwt
    import pytest

    from app.config import Settings

    monkeypatch.delenv("WEBHOOK_ALLOW_HTTP", raising=False)
    monkeypatch.delenv("SUPABASE_JWT_SECRET", raising=False)
    base = dict(environment="production", database_url="postgresql://u:p@h:6543/postgres", supabase_url="https://x.supabase.co")
    s = Settings(**base)
    assert s.database_url.startswith("postgresql+asyncpg://")
    service_role = pyjwt.encode({"role": "service_role"}, "k" * 32, algorithm="HS256")
    for bad in (
        {"database_url": "sqlite+aiosqlite:///x.db"},
        {"supabase_url": None},
        {"supabase_url": "http://x.supabase.co"},
        {"webhook_allow_http": True},
        {"supabase_publishable_key": service_role},
        {"supabase_publishable_key": "sb_secret_abc"},
    ):
        with pytest.raises(ValueError):
            Settings(**{**base, **bad})
    anon = pyjwt.encode({"role": "anon"}, "k" * 32, algorithm="HS256")
    assert Settings(**base, supabase_publishable_key=anon)
