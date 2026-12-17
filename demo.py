"""Modo demo local: SQLite + datos de ejemplo + token de prueba. NO usar en producción.

Uso:  .venv/bin/python demo.py            (arranca en http://127.0.0.1:8000/docs)
      .venv/bin/python demo.py --reset    (borra demo.db y vuelve a sembrar)
"""

import asyncio
import os
import secrets
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB_FILE = HERE / "demo.db"
SECRET_FILE = HERE / ".demo_secret"
TOKEN_FILE = HERE / "demo_token.txt"

if "--reset" in sys.argv and DB_FILE.exists():
    DB_FILE.unlink()

if not SECRET_FILE.exists():
    SECRET_FILE.write_text(secrets.token_urlsafe(48))
DEMO_SECRET = SECRET_FILE.read_text().strip()

os.environ.update(
    DATABASE_URL=f"sqlite+aiosqlite:///{DB_FILE}",
    SUPABASE_JWT_SECRET=DEMO_SECRET,
    SUPABASE_URL="",
    ENVIRONMENT="development",
    WEBHOOK_DISPATCHER_ENABLED="false",
    WEBHOOK_ALLOW_HTTP="true",
    CORS_ORIGINS="[]",
    DEMO_MODE="true",
)

import jwt  # noqa: E402
import uvicorn  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app import db  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.routers.ui import DEMO_USERS  # noqa: E402
from app.models import Base, ExternalRef, Project, ProjectMember, TimeEntry  # noqa: E402


DEMO_USER = DEMO_USERS["demo"][0]
TEAMMATE = DEMO_USERS["teammate"][0]


def make_token(user_id: uuid.UUID, email: str) -> str:
    now = int(time.time())
    return jwt.encode(
        {"sub": str(user_id), "aud": "authenticated", "role": "authenticated",
         "email": email, "iat": now, "exp": now + 30 * 24 * 3600},
        DEMO_SECRET,
        algorithm="HS256",
    )


async def seed() -> None:
    engine = db.init_engine(get_settings())

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    async with db.get_sessionmaker()() as s:
        if await s.scalar(select(func.count()).select_from(Project)):
            await db.dispose_engine()
            return

        web = Project(owner_id=DEMO_USER, name="Portal web cliente", color="#2563eb",
                      description="Desarrollo del portal de autoservicio")
        soporte = Project(owner_id=DEMO_USER, name="Soporte interno", color="#16a34a")
        web.members += [ProjectMember(user_id=DEMO_USER, role="owner"),
                        ProjectMember(user_id=TEAMMATE, role="member")]
        soporte.members.append(ProjectMember(user_id=DEMO_USER, role="owner"))
        s.add_all([web, soporte])
        await s.flush()

        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

        def entry(user, project, day, hour, minutes, desc, billable, refs=()):
            start = today - timedelta(days=day) + timedelta(hours=hour)
            e = TimeEntry(user_id=user, project_id=project.id, description=desc, billable=billable,
                          started_at=start, ended_at=start + timedelta(minutes=minutes),
                          duration_seconds=minutes * 60)
            e.external_refs = [ExternalRef(**r) for r in refs]
            return e

        task_login = {"provider": "tareas", "kind": "task", "external_id": "TAR-101", "title": "Pantalla de login"}
        task_api = {"provider": "tareas", "kind": "task", "external_id": "TAR-102", "title": "Integrar API de pagos"}
        ticket = {"provider": "tiquera", "kind": "ticket", "external_id": "TCK-42", "title": "Impresora no imprime",
                  "url": "https://tiquera.example.com/tickets/42"}

        s.add_all([
            entry(DEMO_USER, web, 3, 9, 150, "Maquetación del login", True, [task_login]),
            entry(DEMO_USER, web, 3, 13, 90, "Revisión con cliente", True),
            entry(DEMO_USER, soporte, 2, 9, 45, "Diagnóstico impresora", False, [ticket]),
            entry(DEMO_USER, web, 2, 11, 180, "Endpoints de pagos", True, [task_api]),
            entry(TEAMMATE, web, 2, 9, 120, "Pruebas de pagos", True, [task_api]),
            entry(DEMO_USER, soporte, 1, 10, 30, "Cambio de tóner y cierre", False, [ticket]),
            entry(DEMO_USER, web, 1, 14, 120, "Validaciones del login", True, [task_login]),
        ])
        await s.commit()
    await db.dispose_engine()


def main() -> None:
    asyncio.run(seed())
    TOKEN_FILE.write_text(
        "Token de PRUEBA del modo demo (válido 30 días, solo funciona contra este servidor local).\n"
        "En http://127.0.0.1:8000/docs pulsa 'Authorize' y pégalo en HTTPBearer.\n\n"
        f"Usuario demo:      {DEMO_USER}\n{make_token(DEMO_USER, 'demo@example.com')}\n\n"
        f"Compañero (miembro): {TEAMMATE}\n{make_token(TEAMMATE, 'equipo@example.com')}\n"
    )
    print("\n  Modo demo listo")
    print("  Sistema:        http://127.0.0.1:8000/")
    print("  Documentación:  http://127.0.0.1:8000/docs")
    print(f"  Token de prueba: en {TOKEN_FILE.name}\n")
    uvicorn.run("app.main:create_app", factory=True, host="127.0.0.1", port=8000, reload=False)


if __name__ == "__main__":
    main()
