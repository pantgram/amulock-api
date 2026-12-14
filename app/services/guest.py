"""Guest app: open a pending claim from the venue QR and read it back. Sessions auto-commit in get_db, so
nothing here commits. The claim lifecycle itself is in services.claim."""

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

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


async def get_venue(db: AsyncSession, venue_token: str) -> dict:
    """Errors: VenueNotFoundError."""
    # One round trip: the venue outer-joined to its open event. The join can't fan out —
    # venue_token is unique and events_one_open_per_venue caps it at one open event.
    row = (
        await db.execute(
            select(
                Venue.id.label("venue_id"),
                Venue.name.label("venue_name"),
                Event.id.label("event_id"),
                Event.name.label("event_name"),
                Event.offer_text,
            )
            .outerjoin(Event, and_(Event.venue_id == Venue.id, Event.status == "open"))
            .where(Venue.venue_token == venue_token)
        )
    ).first()
    if row is None:
        raise VenueNotFoundError()
    return {
        "venue_id": row.venue_id,
        "venue_name": row.venue_name,
        "event": None
        if row.event_id is None
        else {"id": row.event_id, "name": row.event_name, "offer_text": row.offer_text},
    }


async def create_guest_claim(db: AsyncSession, data: GuestClaimCreate) -> dict:
    """A pending claim in the venue's open event. Errors: EventNotOpenError."""
    event = await find_open_event(db, data.venue_id, lock=True)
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
        "created_at": claim.created_at,
        "event_id": claim.event_id,
    }


async def get_guest_claim(db: AsyncSession, guest_token: str) -> dict:
    """Errors: ClaimNotFoundError."""
    row = (
        await db.execute(
            select(Claim.guest_token, Claim.status, Claim.created_at, Claim.event_id).where(
                Claim.guest_token == guest_token
            )
        )
    ).first()
    if row is None:
        raise ClaimNotFoundError()
    return {
        "guest_token": row.guest_token,
        "status": row.status,
        "created_at": row.created_at,
        "event_id": row.event_id,
    }
