"""Races between closing an event and claims in flight, on two real sessions (two transactions).

The HTTP test client runs one request at a time, so these call the services directly: one session does its
work without committing, the other starts and must wait for it.
"""

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import Claim, Position, Venue
from app.schemas.guest import GuestClaimCreate
from app.schemas.venue import ClaimCreateRequest, EventCreateRequest, PositionCreateRequest
from app.services import claim as claim_service
from app.services import guest as guest_service
from app.services import venue as venue_service
from app.tests.conftest import create_venue
from app.utils.errors import EventAlreadyOpenError, EventNotOpenError, PositionAlreadyExistsError

PHONE = {"contact_type": "phone", "contact": "+306912345678"}
# Long enough for the second transaction to reach its lock and block on it.
BLOCK_CHECK_SECONDS = 0.3


async def _close(db, venue, event_id):
    await venue_service.close_event(db, venue, event_id)
    await db.commit()


async def _statuses(session_factory, event_id) -> list[str]:
    async with session_factory() as db:
        return list((await db.scalars(select(Claim.status).where(Claim.event_id == event_id))).all())


@pytest.fixture
async def open_event(session):
    venue = await create_venue(session)
    event = await venue_service.find_open_event(session, venue.id)
    return venue, event


async def test_close_waits_for_a_store_in_flight(session, session_factory, open_event):
    venue, event = open_event
    claim = await claim_service.create_staff_claim(session, venue, ClaimCreateRequest(**PHONE))
    await session.commit()

    async with session_factory() as store_db, session_factory() as close_db:
        await claim_service.store_claim(store_db, venue, claim.id, None)  # not committed yet
        closing = asyncio.create_task(_close(close_db, venue, event.id))
        await asyncio.sleep(BLOCK_CHECK_SECONDS)
        assert not closing.done(), "close must wait for the store"

        await store_db.commit()
        await closing

    # Stored before the close, so the close turned it unclaimed (not left stored in a closed event).
    assert await _statuses(session_factory, event.id) == ["unclaimed"]


async def test_a_new_claim_waits_for_a_close_in_flight(session_factory, open_event):
    venue, event = open_event
    data = GuestClaimCreate(venue_token=venue.venue_token, **PHONE)

    async with session_factory() as close_db, session_factory() as create_db:
        await venue_service.close_event(close_db, venue, event.id)  # not committed yet
        creating = asyncio.create_task(guest_service.create_guest_claim(create_db, data))
        await asyncio.sleep(BLOCK_CHECK_SECONDS)
        assert not creating.done(), "a new claim must wait for the close"

        await close_db.commit()
        with pytest.raises(EventNotOpenError):
            await creating

    # No pending claim left behind in the closed event.
    assert await _statuses(session_factory, event.id) == []


# --- Two devices doing the same thing at once: the database rule decides, the loser gets the domain error ---


async def _race(session_factory, first, second):
    """Run `first` uncommitted, start `second` (which blocks on the same unique row), commit `first`."""
    async with session_factory() as first_db, session_factory() as second_db:
        result = await first(first_db)
        racing = asyncio.create_task(second(second_db))
        await asyncio.sleep(BLOCK_CHECK_SECONDS)
        assert not racing.done(), "the second must wait for the first"
        await first_db.commit()
        try:
            second_result = await racing
        except Exception:
            await second_db.rollback()  # as get_db does
            raise
        await second_db.commit()
        return result, second_result


async def test_two_events_opened_at_once(session, session_factory):
    venue = await create_venue(session, event_status=None)
    drafts = [
        await venue_service.create_event(
            session, venue, EventCreateRequest(name=name, starts_at=datetime.now(timezone.utc))
        )
        for name in ("Friday", "Saturday")
    ]
    await session.commit()

    with pytest.raises(EventAlreadyOpenError):
        await _race(
            session_factory,
            lambda db: venue_service.open_event(db, venue, drafts[0].id),
            lambda db: venue_service.open_event(db, venue, drafts[1].id),
        )


async def test_overlapping_positions_created_at_once(session, session_factory):
    venue = await create_venue(session, zones=())

    with pytest.raises(PositionAlreadyExistsError):
        await _race(
            session_factory,
            lambda db: venue_service.create_positions(db, venue, PositionCreateRequest(from_number=1, to_number=3)),
            lambda db: venue_service.create_positions(db, venue, PositionCreateRequest(from_number=3, to_number=5)),
        )

    async with session_factory() as db:
        assert list((await db.scalars(select(Position.number).order_by(Position.number))).all()) == [1, 2, 3]


async def test_the_same_clerk_account_delivered_twice_at_once(session_factory):
    first, second = await _race(
        session_factory,
        lambda db: venue_service.create_venue_for_account(db, "user_twice"),
        lambda db: venue_service.create_venue_for_account(db, "user_twice"),
    )

    assert first.id == second.id
    async with session_factory() as db:
        assert len((await db.scalars(select(Venue))).all()) == 1
