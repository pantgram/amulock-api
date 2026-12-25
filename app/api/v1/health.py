from datetime import datetime, timezone

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.config.database import DbSession
from app.config.logging_config import logger
from app.schemas.common import HealthResponse
from app.utils.errors import ServiceUnavailableError

router = APIRouter(prefix="/health", tags=["Health"])


@router.get("", response_model=HealthResponse)
async def health_check():
    logger.debug("Health check requested")
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/ready", response_model=HealthResponse)
async def readiness_check(db: DbSession):
    """Readiness: 200 when the database answers, 503 ServiceUnavailableError when it doesn't.
    Liveness (/health) never touches the database, so a DB outage doesn't restart the container."""
    logger.debug("Readiness check requested")
    try:
        await db.execute(select(1))  # raises if the database is not ready
    except (OSError, SQLAlchemyError):
        raise ServiceUnavailableError("Database not ready")
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}
