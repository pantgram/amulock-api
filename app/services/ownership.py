import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, selectinload

from app.models import Claim, Event, Position, Venue
from app.utils.errors import (
    ClaimNotFoundError,
    EventNotFoundError,
    PositionNotFoundError,
)

# ---------- ownership ----------
#
# Called at the start of the services, not injected: each returns the venue's row, or raises its NotFoundError
# (also for another venue's row, so one venue can't tell the other's ids exist). `for_update` locks the row;
# mind the lock order in services.venue (event before its claims).


async def verify_event_ownership(
    event_id: uuid.UUID, db: AsyncSession, venue: Venue, for_update: bool = False
) -> Event:
    stmt = select(Event).where(Event.id == event_id, Event.venue_id == venue.id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    event = await db.scalar(stmt)
    if event is None:
        raise EventNotFoundError()
    return event


async def verify_position_ownership(position_id: uuid.UUID, db: AsyncSession, venue: Venue) -> Position:
    position = await db.scalar(select(Position).where(Position.id == position_id, Position.venue_id == venue.id))
    if position is None:
        raise PositionNotFoundError()
    return position


async def verify_claim_ownership(
    claim_id: uuid.UUID, db: AsyncSession, venue: Venue, for_update: bool = False
) -> Claim:
    """The claim (through its event's venue), with its event and position loaded."""
    stmt = (
        select(Claim)
        .join(Claim.event)
        .options(contains_eager(Claim.event), selectinload(Claim.position))
        .where(Claim.id == claim_id, Event.venue_id == venue.id)
        .execution_options(populate_existing=True)
    )
    if for_update:
        stmt = stmt.with_for_update(of=Claim)
    claim = await db.scalar(stmt)
    if claim is None:
        raise ClaimNotFoundError()
    return claim
