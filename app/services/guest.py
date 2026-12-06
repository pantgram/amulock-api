"""Guest app: open a pending claim from the venue QR and read it back. Sessions auto-commit in get_db, so
nothing here commits. The claim lifecycle itself is in services.claim."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models import Claim, Event, Venue
from app.schemas.guest import GuestClaimCreate
from app.services.venue import find_open_event
from app.utils import contact
from app.utils.errors import (
    ClaimNotFoundError,
    EventNotOpenError,
    VenueNotFoundError,
)
from app.utils.tokens import TokenKind, new_token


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
    return {
        "guest_token": claim.guest_token,
        "status": claim.status,
        "venue_name": claim.event.venue.name,
        "event": claim.event,
        "created_at": claim.created_at,
    }
