import ssl
from typing import Annotated, Any, AsyncGenerator

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config.settings import settings


def build_ssl_context(root_cert: str = "") -> ssl.SSLContext | None:
    """The SSLContext for verified TLS to Postgres: CERT_REQUIRED + check_hostname, i.e. asyncpg's
    verify-full. Trust is anchored in the given PEM bundle (create_default_context(cafile=...) loads
    that file, not the system store alongside it). Empty root_cert → None, and asyncpg uses whatever
    async_database_url carries (sslmode=require, else its 'prefer' default)."""
    if not root_cert:
        return None
    return ssl.create_default_context(cafile=root_cert)


def build_connect_args(command_timeout: int = 0, ssl_context: ssl.SSLContext | None = None) -> dict[str, Any]:
    """The app engine's asyncpg connect_args, as a pure helper so tests can assert it. SQLAlchemy
    merges these over the URL query (immutabledict(...).union(connect_args)), which is how
    ssl_context here takes precedence over any ssl= the URL carries. command_timeout of 0 keeps
    asyncpg's own default (no timeout): asyncpg treats <= 0 as an *immediate* timeout, so 0 must
    never be passed through."""
    args: dict[str, Any] = {
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
    }
    if command_timeout:
        args["command_timeout"] = command_timeout
    if ssl_context is not None:
        args["ssl"] = ssl_context
    return args


engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_size=20,
    max_overflow=10,
    pool_timeout=30,
    pool_recycle=300,
    pool_pre_ping=True,
    # A command stuck longer than DB_COMMAND_TIMEOUT is cancelled: asyncpg raises TimeoutError, the
    # generic handler masks it as a 500 with the request ID, and the worker is freed instead of
    # waiting the query out. Alembic's env.py builds its own engine without connect_args, so long
    # DDL in migrations is never killed.
    connect_args=build_connect_args(settings.db_command_timeout, build_ssl_context(settings.database_ssl_root_cert)),
)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            # Not logged here: AppErrors are expected, and anything else reaches generic_error_handler,
            # which logs it once with the request ID.
            await session.rollback()
            raise
        finally:
            await session.close()


# Inject the session as `db: DbSession`, never bare `Depends(get_db)`. scope="function" runs the commit above
# before the response is sent (the default, "request", commits after it: a failed commit would follow a 2xx,
# and the client's next request might not see the write). Every user must share this one scope, because the
# dependency cache keys on it: a mixed scope gives a request two sessions.
DbSession = Annotated[AsyncSession, Depends(get_db, scope="function")]
