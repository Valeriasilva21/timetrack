"""Run with: uvicorn app.main:create_app --factory"""

import asyncio
import contextlib
import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.config import Settings, get_settings
from app.db import dispose_engine, get_sessionmaker, init_engine
from app.errors import register_error_handlers
from pathlib import Path

from fastapi.staticfiles import StaticFiles

from app.routers import integrations, projects, reports, time_entries, ui
from app.webhooks import run_dispatcher

logger = logging.getLogger("app")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        init_engine(settings)
        task = None
        if settings.webhook_dispatcher_enabled:
            task = asyncio.create_task(run_dispatcher(get_sessionmaker(), settings))
        try:
            yield
        finally:
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await dispose_engine()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description=(
            "Registro de horas con temporizador, reportes y puntos de integración "
            "(referencias externas, API keys y webhooks) para gestores de tareas y tiqueras."
        ),
        lifespan=lifespan,
        docs_url=None if settings.environment == "production" else "/docs",
        redoc_url=None,
    )

    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "PATCH", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID"],
            expose_headers=["X-Request-ID"],
        )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        incoming = request.headers.get("x-request-id", "")
        request_id = incoming if 0 < len(incoming) <= 100 else str(uuid.uuid4())
        request.state.request_id = request_id
        start = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "%s %s %s %.1fms rid=%s",
            request.method, request.url.path, response.status_code,
            (time.perf_counter() - start) * 1000, request_id,
        )
        return response

    register_error_handlers(app)

    @app.get("/health", tags=["health"])
    async def health():
        return {"status": "ok"}

    @app.get("/health/ready", tags=["health"])
    async def ready():
        async with get_sessionmaker()() as session:
            await session.execute(text("select 1"))
        return {"status": "ready"}

    app.include_router(projects.router)
    app.include_router(time_entries.router)
    app.include_router(reports.router)
    app.include_router(integrations.router)
    app.include_router(ui.build_router(settings))

    # Web interface. Mounted last so every API route above takes precedence.
    static_dir = Path(__file__).resolve().parent.parent / "static"
    if static_dir.is_dir():
        app.mount("/", StaticFiles(directory=static_dir, html=True), name="ui")
    return app

