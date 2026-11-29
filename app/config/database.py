from typing import Annotated, AsyncGenerator

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config.settings import settings

engine = create_async_engine(
    settings.async_database_url,
    echo=False,
    pool_size=20,
    max_overflow=10,
    pool_timeout=30,
    pool_recycle=300,
    pool_pre_ping=True,
    connect_args={
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
    },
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
