from collections.abc import AsyncIterator

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings

_engine: AsyncEngine | None = None
_sessionmaker: async_sessionmaker[AsyncSession] | None = None


def init_engine(settings: Settings) -> AsyncEngine:
    global _engine, _sessionmaker
    connect_args: dict = {}
    kwargs: dict = {"echo": settings.db_echo}
    if settings.database_url.startswith("postgresql"):
        connect_args["server_settings"] = {"timezone": "UTC", "application_name": "timetrack-api"}
        if settings.db_pooler_mode == "transaction":
            # Supavisor/PgBouncer in transaction mode cannot hold prepared statements.
            connect_args["statement_cache_size"] = 0
            connect_args["prepared_statement_cache_size"] = 0
        kwargs.update(pool_pre_ping=True, pool_size=5, max_overflow=10)
        # Models are schema-less; every statement is routed to the configured schema.
        kwargs["execution_options"] = {"schema_translate_map": {None: settings.db_schema}}
    _engine = create_async_engine(settings.database_url, connect_args=connect_args, **kwargs)
    if _engine.dialect.name == "sqlite":
        # Local/demo/test only: SQLite needs foreign keys switched on per connection.
        @event.listens_for(_engine.sync_engine, "connect")
        def _sqlite_fk(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    _sessionmaker = async_sessionmaker(_engine, expire_on_commit=False)
    return _engine


def get_sessionmaker() -> async_sessionmaker[AsyncSession]:
    if _sessionmaker is None:
        raise RuntimeError("Database engine not initialised")
    return _sessionmaker


async def dispose_engine() -> None:
    global _engine, _sessionmaker
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None


async def get_session() -> AsyncIterator[AsyncSession]:
    async with get_sessionmaker()() as session:
        yield session
