"""Claim lifecycle for the Venue and Guest apps. Sessions auto-commit in get_db, so nothing here commits.

    pending ──store──► stored ──collect──► collected
                         │                    ▲
                   event closes               │
                         ▼                    │
                     unclaimed ───collect─────┘

Claims can't be cancelled: closing an event deletes its pending claims (see services.venue.close_event),
and a background task will delete pending claims left too long.
"""

import uuid

from sqlalchemy import exists, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, joinedload, selectinload

from app.models import Claim, Event, Position, Venue
from app.schemas.guest import GuestClaimCreate
from app.schemas.venue import ClaimCreateRequest, ClaimSearchRequest
from app.services.ownership import verify_claim_ownership, verify_event_ownership
from app.services.venue import find_open_event
from app.utils import contact
from app.utils.errors import (
    ClaimNotFoundError,
    ClaimWrongStateError,
    EventNotOpenError,
    NoFreePositionError,
    PositionNotFoundError,
    PositionOccupiedError,
    VenueNotFoundError,
)
from app.utils.tokens import TokenKind, new_token

SEARCH_LIMIT = 50


def _venue_claims():
    """Claims joined to their event, so queries can filter by Event.venue_id."""
    return select(Claim).join(Claim.event).options(contains_eager(Claim.event), selectinload(Claim.position))


async def _lock_event_of_claim(db: AsyncSession, venue: Venue, claim_id: uuid.UUID) -> None:
    """Lock the claim's event FOR SHARE (and refresh it) before the claim itself is locked, so a close of
    the event can't run between the status check and the store. Event before claim, as in close_event."""
    stmt = (
        select(Event)
        .join(Claim, Claim.event_id == Event.id)
        .where(Claim.id == claim_id, Event.venue_id == venue.id)
        .with_for_update(of=Event, read=True)
        .execution_options(populate_existing=True)
    )
    if await db.scalar(stmt) is None:
        raise ClaimNotFoundError()


async def _pick_position(
    db: AsyncSession, venue: Venue, event_id: uuid.UUID, position_id: uuid.UUID | None
) -> Position:
    """The chosen position if free, else the next free active one (lowest zone, then number)."""
    occupied = select(Claim.position_id).where(
        Claim.event_id == event_id, Claim.status == "stored", Claim.position_id.is_not(None)
    )
    if position_id is not None:
        position = await db.scalar(
            select(Position).where(Position.id == position_id, Position.venue_id == venue.id, Position.is_active)
        )
        if position is None:
            raise PositionNotFoundError()
        taken = exists().where(Claim.event_id == event_id, Claim.status == "stored", Claim.position_id == position.id)
        if await db.scalar(select(taken)):
            raise PositionOccupiedError(f"{position.label} already holds a stored claim")
        return position
    position = await db.scalar(
        select(Position)
        .where(Position.venue_id == venue.id, Position.is_active, Position.id.not_in(occupied))
        .order_by(Position.zone, Position.number)
        .limit(1)
    )
    if position is None:
        raise NoFreePositionError()
    return position


async def _store(db: AsyncSession, venue: Venue, claim: Claim, position_id: uuid.UUID | None) -> None:
    if claim.event.status != "open":
        raise EventNotOpenError()
    position = await _pick_position(db, venue, claim.event_id, position_id)
    claim.position_id = position.id
    claim.status = "stored"
    claim.stored_at = func.now()
    try:
        await db.flush()
    except IntegrityError:
        # Another attendant stored a claim on the same position a moment ago (claims_one_per_position).
        raise PositionOccupiedError(f"{position.label} was just taken; try again")


# ---------- Venue app ----------


async def create_staff_claim(db: AsyncSession, venue: Venue, data: ClaimCreateRequest) -> Claim:
    """A claim in the open event, optionally stored at once. Errors: EventNotOpenError, plus store()'s."""
    event = await find_open_event(db, venue.id, lock=True)
    if event is None:
        raise EventNotOpenError()
    claim = Claim(
        event_id=event.id,
        guest_token=new_token(TokenKind.CLAIM),
        contact_type=data.contact_type,
        contact_encrypted=contact.encrypt(data.contact),
        contact_hash=contact.hash_contact(data.contact),
        source="staff",
        note=data.note or None,
    )
    claim.event = event
    db.add(claim)
    await db.flush()
    if data.store or data.position_id is not None:
        await _store(db, venue, claim, data.position_id)
    return await verify_claim_ownership(claim.id, db, venue)


async def get_claim(db: AsyncSession, venue: Venue, claim_id: uuid.UUID) -> Claim:
    """Errors: ClaimNotFoundError."""
    return await verify_claim_ownership(claim_id, db, venue)


async def get_claim_by_token(db: AsyncSession, venue: Venue, guest_token: str) -> Claim:
    """What staff get when scanning a guest's claim QR. Errors: ClaimNotFoundError."""
    claim = await db.scalar(_venue_claims().where(Claim.guest_token == guest_token, Event.venue_id == venue.id))
    if claim is None:
        raise ClaimNotFoundError()
    return claim


async def list_event_claims(db: AsyncSession, venue: Venue, event_id: uuid.UUID, status: str | None) -> list[Claim]:
    """The event's claims, oldest first. Errors: EventNotFoundError."""
    event = await verify_event_ownership(event_id, db, venue)
    stmt = _venue_claims().where(Claim.event_id == event.id).order_by(Claim.created_at)
    if status is not None:
        stmt = stmt.where(Claim.status == status)
    return list((await db.scalars(stmt)).all())


async def search_claims(db: AsyncSession, venue: Venue, data: ClaimSearchRequest) -> list[Claim]:
    """Claims with this exact contact, newest first (at most 50)."""
    stmt = (
        _venue_claims()
        .where(Event.venue_id == venue.id, Claim.contact_hash == contact.hash_contact(data.contact))
        .order_by(Claim.created_at.desc())
        .limit(SEARCH_LIMIT)
    )
    if data.event_id is not None:
        stmt = stmt.where(Claim.event_id == data.event_id)
    return list((await db.scalars(stmt)).all())


async def store_claim(db: AsyncSession, venue: Venue, claim_id: uuid.UUID, position_id: uuid.UUID | None) -> Claim:
    """pending → stored, at the chosen position or the next free one.

    Errors: ClaimNotFoundError, ClaimWrongStateError, EventNotOpenError, PositionNotFoundError,
    PositionOccupiedError, NoFreePositionError.
    """
    await _lock_event_of_claim(db, venue, claim_id)
    claim = await verify_claim_ownership(claim_id, db, venue, for_update=True)
    if claim.status != "pending":
        raise ClaimWrongStateError(f"Only a pending claim can be stored; this one is {claim.status}")
    await _store(db, venue, claim, position_id)
    return await verify_claim_ownership(claim.id, db, venue)


async def collect_claim(db: AsyncSession, venue: Venue, claim_id: uuid.UUID) -> Claim:
    """stored or unclaimed → collected. Errors: ClaimNotFoundError, ClaimWrongStateError."""
    claim = await verify_claim_ownership(claim_id, db, venue, for_update=True)
    if claim.status not in ("stored", "unclaimed"):
        raise ClaimWrongStateError(f"Only a stored or unclaimed claim can be collected; this one is {claim.status}")
    claim.status = "collected"
    claim.collected_at = func.now()
    await db.flush()
    return await verify_claim_ownership(claim.id, db, venue)


# ---------- Guest app ----------


async def _venue_by_token(db: AsyncSession, venue_token: str) -> Venue:
    venue = await db.scalar(select(Venue).where(Venue.venue_token == venue_token))
    if venue is None:
        raise VenueNotFoundError()
    return venue


async def get_venue(db: AsyncSession, venue_token: str) -> dict:
    """Errors: VenueNotFoundError."""
    venue = await _venue_by_token(db, venue_token)
    return {"venue_name": venue.name, "event": await find_open_event(db, venue.id)}


async def create_guest_claim(db: AsyncSession, data: GuestClaimCreate) -> dict:
    """A pending claim in the venue's open event. Errors: VenueNotFoundError, EventNotOpenError."""
    venue = await _venue_by_token(db, data.venue_token)
    event = await find_open_event(db, venue.id, lock=True)
    if event is None:
        raise EventNotOpenError()
    claim = Claim(
        event_id=event.id,
        guest_token=new_token(TokenKind.CLAIM),
        contact_type=data.contact_type,
        contact_encrypted=contact.encrypt(data.contact),
        contact_hash=contact.hash_contact(data.contact),
        source="guest",
        note=data.note or None,
    )
    db.add(claim)
    await db.flush()
    return {
            "guest_token": claim.guest_token,
            "status": claim.status,
            "venue_name": venue.name,
            "event": event,
            "created_at": claim.created_at,
        }


async def get_guest_claim(db: AsyncSession, guest_token: str) -> dict:
    """Errors: ClaimNotFoundError."""
    claim = await db.scalar(
            select(Claim)
            .where(Claim.guest_token == guest_token)
            .options(joinedload(Claim.event).joinedload(Event.venue))
            .execution_options(populate_existing=True)
        )
    if claim is None:
            raise ClaimNotFoundError()
    return  {
            "guest_token": claim.guest_token,
            "status": claim.status,
            "venue_name": claim.event.venue.name,
            "event": claim.event,
            "created_at": claim.created_at,
        }
