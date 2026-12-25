"""Events and positions for the Venue app. Sessions auto-commit in get_db, so nothing here commits."""

import uuid

from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Claim, Event, Position, Venue
from app.schemas.venue import (
    EventCreateRequest,
    EventUpdateRequest,
    PositionCreateRequest,
    PositionUpdateRequest,
    VenueUpdateRequest,
)
from app.services.ownership import verify_event_ownership, verify_position_ownership
from app.utils.errors import (
    EventAlreadyOpenError,
    EventNotOpenError,
    EventWrongStateError,
    NotFoundError,
    PositionAlreadyExistsError,
)
from app.utils.tokens import TokenKind, new_token


def _violates(exc: IntegrityError, constraint: str) -> bool:
    """Whether the error is a violation of this named constraint (asyncpg reports the name)."""
    return getattr(exc.orig.__cause__, "constraint_name", None) == constraint


# ---------- venue ----------


async def update_venue(db: AsyncSession, venue: Venue, data: VenueUpdateRequest) -> Venue:
    venue.name = data.name
    return venue


async def rotate_venue_token(db: AsyncSession, venue: Venue) -> Venue:
    """Replace the token encoded in the venue QR with a fresh one. A leaked (or lost, once printed) QR is
    revoked immediately: guests scanning it get VenueNotFoundError ("Unknown venue QR"). Claims guests
    already opened are unaffected — their c_ token is independent — and the counter devices keep working,
    because they sign in with Clerk, not the QR. Reprint the QR after rotating.

    Re-reads the venue FOR UPDATE (lock before mutate, as on the events): two devices rotating at once
    each assign a random token, so the last commit wins and there is no unique risk.
    """
    venue = await db.scalar(
        select(Venue).where(Venue.id == venue.id).with_for_update().execution_options(populate_existing=True)
    )
    if venue is None:  # deleted while this request waited on the lock
        raise NotFoundError("Venue not found")
    venue.venue_token = new_token(TokenKind.VENUE)
    await db.flush()
    return venue


# ---------- events ----------
#
# Locking: close_event locks the event FOR UPDATE; storing or creating a claim locks it FOR SHARE first
# (find_open_event(lock=True), claim.store_claim). Shared locks don't block each other, so claims flow
# freely while the event is open; a close waits for the claims in flight, and claims that arrive during a
# close wait for it and then see the event closed. Always lock the event before its claims, never after:
# the other order deadlocks with close_event.
# Every change to an event row (update, open, close, delete) takes it FOR UPDATE, so a request that waited
# for the lock re-reads the row: it sees the new status, or that the event was deleted (EventNotFoundError
# rather than an UPDATE that matches no row). open_event and delete_event count the event's claims once they
# hold the lock, so the count is stable while they decide on it.


async def find_open_event(db: AsyncSession, venue_id: uuid.UUID, lock: bool = False) -> Event | None:
    """The venue's open event. `lock=True` holds it FOR SHARE until commit, so it can't close meanwhile."""
    stmt = select(Event).where(Event.venue_id == venue_id, Event.status == "open")
    if lock:
        # populate_existing: after waiting on a close, the session must not keep a stale copy of the event.
        stmt = stmt.with_for_update(read=True).execution_options(populate_existing=True)
    return await db.scalar(stmt)


async def get_current_event(db: AsyncSession, venue: Venue) -> Event:
    """Errors: EventNotOpenError."""
    event = await find_open_event(db, venue.id)
    if event is None:
        raise EventNotOpenError()
    return event


async def list_events(db: AsyncSession, venue: Venue, page_size: int, offset: int) -> list[Event]:
    """Newest first; id breaks ties so the order is stable."""
    rows = await db.scalars(
        select(Event)
        .where(Event.venue_id == venue.id)
        .order_by(Event.starts_at.desc(), Event.id)
        .limit(page_size)
        .offset(offset)
    )
    return list(rows.all())


async def get_event(db: AsyncSession, venue: Venue, event_id: uuid.UUID) -> Event:
    """Errors: EventNotFoundError."""
    return await verify_event_ownership(event_id, db, venue)


async def create_event(db: AsyncSession, venue: Venue, data: EventCreateRequest) -> Event:
    """A draft event; open it when the cloakroom opens."""
    event = Event(venue_id=venue.id, name=data.name, starts_at=data.starts_at, offer_text=data.offer_text)
    db.add(event)
    await db.flush()
    await db.refresh(event)
    return event


async def update_event(db: AsyncSession, venue: Venue, event_id: uuid.UUID, data: EventUpdateRequest) -> Event:
    """Errors: EventNotFoundError, EventWrongStateError (closed)."""
    event = await verify_event_ownership(event_id, db, venue, for_update=True)
    if event.status == "closed":
        raise EventWrongStateError("A closed event can't be edited")
    changes = data.model_dump(exclude_unset=True)
    for field in ("name", "starts_at"):
        if field in changes and changes[field] is None:
            changes.pop(field)
    for field, value in changes.items():
        setattr(event, field, value)
    await db.flush()
    await db.refresh(event)
    return event


async def _has_claims(db: AsyncSession, event_id: uuid.UUID) -> bool:
    """Whether the event holds any claim, in any status. Call it with the event locked FOR UPDATE: a new
    claim then can't appear, because creating one needs the open event and a shared lock on it."""
    return bool(await db.scalar(select(func.count()).select_from(Claim).where(Claim.event_id == event_id)))


async def open_event(db: AsyncSession, venue: Venue, event_id: uuid.UUID) -> Event:
    """draft → open, or closed → open while the event holds no claims. Errors: EventNotFoundError,
    EventWrongStateError (closed, with claims), EventAlreadyOpenError."""
    event = await verify_event_ownership(event_id, db, venue, for_update=True)
    if event.status == "open":
        raise EventAlreadyOpenError()
    if event.status == "closed":
        if await _has_claims(db, event.id):
            raise EventWrongStateError("A closed event with claims can't be reopened")
        event.closed_at = None
    event.status = "open"
    event.opened_at = func.now()
    try:
        await db.flush()
    except IntegrityError as exc:
        # Another device opened an event a moment ago (events_one_open_per_venue).
        if _violates(exc, "events_one_open_per_venue"):
            raise EventAlreadyOpenError()
        raise
    await db.refresh(event)
    return event


async def close_event(db: AsyncSession, venue: Venue, event_id: uuid.UUID) -> Event:
    """open → closed. Items still stored become unclaimed; pending claims (never dropped off) are deleted.

    Errors: EventNotFoundError, EventNotOpenError.
    """
    event = await verify_event_ownership(event_id, db, venue, for_update=True)
    if event.status != "open":
        raise EventNotOpenError("Only an open event can be closed")
    event.status = "closed"
    event.closed_at = func.now()
    await db.execute(
        update(Claim).where(Claim.event_id == event.id, Claim.status == "stored").values(status="unclaimed"),
        execution_options={"synchronize_session": False},
    )
    await db.execute(
        delete(Claim).where(Claim.event_id == event.id, Claim.status == "pending"),
        execution_options={"synchronize_session": False},
    )
    await db.flush()
    await db.refresh(event)
    return event


async def delete_event(db: AsyncSession, venue: Venue, event_id: uuid.UUID) -> None:
    """Remove an event for good: a draft, or a closed event that holds no claims. An open event must be
    closed first; a closed event with claims is kept, because its claims hold guest contacts until contact
    retention is built (as in remove_venue_for_account).

    Errors: EventNotFoundError, EventWrongStateError (open, or closed with claims).
    """
    event = await verify_event_ownership(event_id, db, venue, for_update=True)
    if event.status == "open":
        raise EventWrongStateError("An open event can't be deleted; close it first")
    if event.status == "closed" and await _has_claims(db, event.id):
        raise EventWrongStateError("A closed event with claims can't be deleted")
    # A draft never had claims (they're only created in the open event). Should one exist anyway, the
    # foreign key from claims refuses the delete rather than dropping a guest's contact with the event.
    await db.delete(event)
    await db.flush()


# ---------- positions ----------


async def list_positions(db: AsyncSession, venue: Venue) -> list[Position]:
    """All positions ordered by zone, then number."""
    rows = await db.scalars(
        select(Position).where(Position.venue_id == venue.id).order_by(Position.zone, Position.number)
    )
    return list(rows.all())


async def create_positions(db: AsyncSession, venue: Venue, data: PositionCreateRequest) -> list[Position]:
    """Errors: PositionAlreadyExistsError (if any number in the range exists in that zone)."""
    numbers = range(data.from_number, data.to_number + 1)
    existing = await db.scalars(
        select(Position.number).where(
            Position.venue_id == venue.id, Position.zone == data.zone, Position.number.in_(numbers)
        )
    )
    taken = sorted(existing.all())
    if taken:
        label = f"{data.zone}-{taken[0]}" if data.zone else str(taken[0])
        raise PositionAlreadyExistsError(f"Position {label} already exists")
    positions = [Position(venue_id=venue.id, zone=data.zone, number=n, is_active=True) for n in numbers]
    db.add_all(positions)
    try:
        await db.flush()
    except IntegrityError as exc:
        # Another device created some of these positions a moment ago.
        if _violates(exc, "positions_venue_id_zone_number_key"):
            raise PositionAlreadyExistsError()
        raise
    return positions


async def update_position(
    db: AsyncSession, venue: Venue, position_id: uuid.UUID, data: PositionUpdateRequest
) -> Position:
    """Errors: PositionNotFoundError."""
    position = await verify_position_ownership(position_id, db, venue)
    position.is_active = data.is_active
    await db.flush()
    return position


# ---------- accounts (Clerk webhook) ----------

# venues.name is NOT NULL; the venue replaces this through the Venue endpoints.
NEW_VENUE_NAME = "New venue"


async def find_venue_by_clerk_id(db: AsyncSession, clerk_id: str) -> Venue | None:
    return await db.scalar(select(Venue).where(Venue.clerk_id == clerk_id))


async def create_venue_for_account(db: AsyncSession, clerk_id: str) -> Venue:
    """Link a new Clerk account to a new, empty venue (no positions, no events) named
    NEW_VENUE_NAME until the venue sets its own. Idempotent: an account that already has a venue
    gets it back unchanged."""
    venue = await find_venue_by_clerk_id(db, clerk_id)
    if venue is not None:
        return venue
    venue = Venue(clerk_id=clerk_id, name=NEW_VENUE_NAME, venue_token=new_token(TokenKind.VENUE))
    try:
        # A savepoint, so a lost race rolls back only the insert and the session can still read.
        async with db.begin_nested():
            db.add(venue)
    except IntegrityError as exc:
        # Clerk delivered the same event twice at once, and the other delivery created the venue.
        if not _violates(exc, "venues_clerk_id_key"):
            raise
        venue = await find_venue_by_clerk_id(db, clerk_id)
    return venue


async def remove_venue_for_account(db: AsyncSession, clerk_id: str) -> bool:
    """Delete the account's venue and its positions, but only if it holds no events (a venue gets there by
    deleting its drafts and its empty closed events): events hold claims and guest contacts, which are kept
    until contact retention is built. Returns whether it was deleted (False also when the account has no
    venue)."""
    venue = await find_venue_by_clerk_id(db, clerk_id)
    if venue is None:
        return False
    if await db.scalar(select(func.count()).select_from(Event).where(Event.venue_id == venue.id)):
        return False
    await db.execute(delete(Position).where(Position.venue_id == venue.id))
    await db.delete(venue)
    await db.flush()
    return True
