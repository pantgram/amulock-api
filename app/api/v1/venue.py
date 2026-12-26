"""Venue app endpoints. Require the venue's Clerk account; everything is scoped to that venue."""

import uuid
from typing import Annotated

from fastapi import APIRouter, Path, Query, Request, status

from app.config.database import DbSession
from app.config.limiter import limiter
from app.config.settings import settings
from app.dependencies.auth import CurrentVenue
from app.schemas.common import ClaimSource, ClaimStatus, SortField, SortOrder
from app.schemas.venue import (
    ClaimCreateRequest,
    ClaimMoveRequest,
    ClaimResponse,
    ClaimSearchRequest,
    ClaimStoreRequest,
    EventCreateRequest,
    EventResponse,
    EventUpdateRequest,
    PositionCreateRequest,
    PositionResponse,
    PositionUpdateRequest,
    VenueResponse,
    VenueUpdateRequest,
)
from app.services import claim as claim_service
from app.services import venue as venue_service
from app.utils.tokens import TOKEN_PATTERN

router = APIRouter(prefix="/venue", tags=["Venue"])


@router.get("/me", response_model=VenueResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def get_me(request: Request, venue: CurrentVenue):
    return venue


@router.patch("/me", response_model=VenueResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def update_me(request: Request, data: VenueUpdateRequest, venue: CurrentVenue, db: DbSession):
    """Set the venue's name (new accounts start as "New venue")."""
    return await venue_service.update_venue(db, venue, data)


@router.post("/me/rotate-token", response_model=VenueResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def rotate_token(request: Request, venue: CurrentVenue, db: DbSession):
    """Replace the venue QR's token: the old QR dies at once (reprint it), claims guests already opened
    are unaffected, and the counter devices keep working (they sign in with Clerk)."""
    return await venue_service.rotate_venue_token(db, venue)


# ---------- events ----------


@router.get("/events", response_model=list[EventResponse])
@limiter.limit(lambda: settings.venue_rate_limit)
async def list_events(
    request: Request,
    venue: CurrentVenue,
    db: DbSession,
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(20, alias="pageSize", ge=1, le=100, description="Items per page"),
):
    """The venue's events, newest first, paginated (page/pageSize; a short page is the last)."""
    offset = (page - 1) * page_size
    return await venue_service.list_events(db, venue, page_size, offset)


@router.post("/events", response_model=EventResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(lambda: settings.venue_rate_limit)
async def create_event(request: Request, data: EventCreateRequest, venue: CurrentVenue, db: DbSession):
    """Create a draft event. Open it with POST /events/{eventId}/open."""
    return await venue_service.create_event(db, venue, data)


@router.get("/events/current", response_model=EventResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def get_current_event(request: Request, venue: CurrentVenue, db: DbSession):
    """The open event. Errors: EventNotOpenError."""
    return await venue_service.get_current_event(db, venue)


@router.get("/events/{event_id}", response_model=EventResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def get_event(request: Request, event_id: uuid.UUID, venue: CurrentVenue, db: DbSession):
    """Errors: EventNotFoundError."""
    return await venue_service.get_event(db, venue, event_id)


@router.patch("/events/{event_id}", response_model=EventResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def update_event(
    request: Request, event_id: uuid.UUID, data: EventUpdateRequest, venue: CurrentVenue, db: DbSession
):
    """Errors: EventNotFoundError, EventWrongStateError (closed)."""
    return await venue_service.update_event(db, venue, event_id, data)


@router.post("/events/{event_id}/open", response_model=EventResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def open_event(request: Request, event_id: uuid.UUID, venue: CurrentVenue, db: DbSession):
    """Open the cloakroom: a draft, or a closed event that holds no claims. Errors: EventNotFoundError,
    EventWrongStateError (closed, with claims), EventAlreadyOpenError."""
    return await venue_service.open_event(db, venue, event_id)


@router.post("/events/{event_id}/close", response_model=EventResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def close_event(request: Request, event_id: uuid.UUID, venue: CurrentVenue, db: DbSession):
    """Close the cloakroom: stored claims become unclaimed, pending ones are deleted.

    Errors: EventNotFoundError, EventNotOpenError.
    """
    return await venue_service.close_event(db, venue, event_id)


@router.delete("/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(lambda: settings.venue_rate_limit)
async def delete_event(request: Request, event_id: uuid.UUID, venue: CurrentVenue, db: DbSession):
    """Delete an event for good: a draft, or a closed event that holds no claims. An open event must be
    closed first; a closed event with claims is kept. Errors: EventNotFoundError, EventWrongStateError
    (open, or closed with claims).
    """
    await venue_service.delete_event(db, venue, event_id)


# ---------- positions ----------


@router.get("/positions", response_model=list[PositionResponse])
@limiter.limit(lambda: settings.venue_rate_limit)
async def list_positions(request: Request, venue: CurrentVenue, db: DbSession):
    """All positions, ordered by zone, then number."""
    return await venue_service.list_positions(db, venue)


@router.post("/positions", response_model=list[PositionResponse], status_code=status.HTTP_201_CREATED)
@limiter.limit(lambda: settings.venue_rate_limit)
async def create_positions(request: Request, data: PositionCreateRequest, venue: CurrentVenue, db: DbSession):
    """Create a range of positions in one zone. Errors: PositionAlreadyExistsError."""
    return await venue_service.create_positions(db, venue, data)


@router.patch("/positions/{position_id}", response_model=PositionResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def update_position(
    request: Request,
    position_id: uuid.UUID,
    data: PositionUpdateRequest,
    venue: CurrentVenue,
    db: DbSession,
):
    """Activate or deactivate a position. Errors: PositionNotFoundError."""
    return await venue_service.update_position(db, venue, position_id, data)


# ---------- claims ----------


@router.post("/claims", response_model=ClaimResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(lambda: settings.venue_rate_limit)
async def create_claim(request: Request, data: ClaimCreateRequest, venue: CurrentVenue, db: DbSession):
    """Create a claim for a guest at the counter (source "staff"), optionally storing it right away.

    positionId implies storing: the claim is stored there immediately.

    Errors: EventNotOpenError; with store: PositionNotFoundError, PositionOccupiedError, NoFreePositionError.
    """
    return await claim_service.create_staff_claim(db, venue, data)


@router.post("/claims/search", response_model=list[ClaimResponse])
@limiter.limit(lambda: settings.venue_rate_limit)
async def search_claims(request: Request, data: ClaimSearchRequest, venue: CurrentVenue, db: DbSession):
    """Find claims by the guest's phone or email (exact match), newest first. POST keeps contacts out of URLs."""
    return await claim_service.search_claims(db, venue, data)


@router.get("/claims", response_model=list[ClaimResponse])
@limiter.limit(lambda: settings.venue_rate_limit)
async def list_claims(
    request: Request,
    venue: CurrentVenue,
    db: DbSession,
    claim_status: Annotated[ClaimStatus | None, Query(alias="status")] = None,
    source: ClaimSource | None = None,
    event_id: Annotated[uuid.UUID | None, Query(alias="eventId")] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, alias="pageSize", ge=1, le=100),
    sort_by: SortField = Query(SortField.CREATED_AT, alias="sortBy"),
    sort_order: SortOrder = Query(SortOrder.DESC, alias="sortOrder"),
):
    """The venue's claims, paginated: one event's (eventId) or every event's. Newest first by
    default — a change from the old per-event list, which was oldest first; sortBy/sortOrder
    (nulls last, id tiebreak). Errors: EventNotFoundError (unknown or foreign eventId)."""
    offset = (page - 1) * page_size
    return await claim_service.list_claims(
        db, venue, event_id, claim_status, source, offset, page_size, sort_by, sort_order
    )


@router.get("/claims/by-token/{guest_token}", response_model=ClaimResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def get_claim_by_token(
    request: Request,
    guest_token: Annotated[str, Path(pattern=TOKEN_PATTERN)],
    venue: CurrentVenue,
    db: DbSession,
):
    """The claim behind a scanned guest QR. Errors: ClaimNotFoundError."""
    return await claim_service.get_claim_by_token(db, venue, guest_token)


@router.get("/claims/{claim_id}", response_model=ClaimResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def get_claim(request: Request, claim_id: uuid.UUID, venue: CurrentVenue, db: DbSession):
    """Errors: ClaimNotFoundError."""
    return await claim_service.get_claim(db, venue, claim_id)


@router.post("/claims/{claim_id}/store", response_model=ClaimResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def store_claim(
    request: Request,
    claim_id: uuid.UUID,
    data: ClaimStoreRequest,
    venue: CurrentVenue,
    db: DbSession,
):
    """Drop-off: pending → stored, at the chosen position or the next free one.

    Errors: ClaimNotFoundError, ClaimWrongStateError, EventNotOpenError, PositionNotFoundError,
    PositionOccupiedError, NoFreePositionError.
    """
    return await claim_service.store_claim(db, venue, claim_id, data.position_id)


@router.post("/claims/{claim_id}/move", response_model=ClaimResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def move_claim(request: Request, claim_id: uuid.UUID, data: ClaimMoveRequest, venue: CurrentVenue, db: DbSession):
    """Move a stored claim to another position (a no-op if it's already there).

    Errors: ClaimNotFoundError, ClaimWrongStateError (not stored), PositionNotFoundError,
    PositionOccupiedError.
    """
    return await claim_service.move_claim(db, venue, claim_id, data.position_id)


@router.post("/claims/{claim_id}/collect", response_model=ClaimResponse)
@limiter.limit(lambda: settings.venue_rate_limit)
async def collect_claim(request: Request, claim_id: uuid.UUID, venue: CurrentVenue, db: DbSession):
    """Pickup: stored or unclaimed → collected. Errors: ClaimNotFoundError, ClaimWrongStateError."""
    return await claim_service.collect_claim(db, venue, claim_id)
