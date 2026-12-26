"""Races between closing an event and claims in flight, on two real sessions (two transactions).

The HTTP test client runs one request at a time, so these call the services directly: one session does its
work without committing, the other starts and must wait for it.
"""

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.models import Claim, Event, Position, Venue
from app.schemas.guest import GuestClaimCreate
from app.schemas.venue import ClaimCreateRequest, EventCreateRequest, EventUpdateRequest, PositionCreateRequest
from app.services import claim as claim_service
from app.services import guest as guest_service
from app.services import venue as venue_service
from app.tests.conftest import create_venue
from app.utils.errors import (
    ClaimWrongStateError,
    EventAlreadyOpenError,
    EventNotFoundError,
    EventNotOpenError,
    EventWrongStateError,
    PositionAlreadyExistsError,
    PositionOccupiedError,
)

PHONE = {"contact_type": "phone", "contact": "+306912345678"}
# Long enough for the second transaction to reach its lock and block on it.
BLOCK_CHECK_SECONDS = 0.3


async def _close(db, venue, event_id):
    await venue_service.close_event(db, venue, event_id)
    await db.commit()


async def _statuses(session_factory, event_id) -> list[str]:
    async with session_factory() as db:
        return list((await db.scalars(select(Claim.status).where(Claim.event_id == event_id))).all())


async def _event_status(session_factory, event_id) -> str | None:
    """The event's status, or None once it's deleted."""
    async with session_factory() as db:
        return await db.scalar(select(Event.status).where(Event.id == event_id))


async def _position(session, venue, index) -> Position:
    """The venue's (index)th position, ordered by zone then number (A-1 is index 0)."""
    stmt = select(Position).where(Position.venue_id == venue.id).order_by(Position.zone, Position.number)
    return list((await session.scalars(stmt)).all())[index]


async def _labels(session_factory, event_id) -> list[str]:
    """Sorted labels of the positions the event's claims hold (a pending claim holds none)."""
    async with session_factory() as db:
        rows = (
            await db.execute(
                select(Position.zone, Position.number)
                .join(Claim, Claim.position_id == Position.id)
                .where(Claim.event_id == event_id)
            )
        ).all()
    return sorted(f"{zone}-{number}" if zone else str(number) for zone, number in rows)


@pytest.fixture
async def open_event(session):
    venue = await create_venue(session)
    event = await venue_service.find_open_event(session, venue.id)
    return venue, event


@pytest.fixture
async def draft(session):
    """A venue whose only event is a draft (so opening it can't trip events_one_open_per_venue)."""
    venue = await create_venue(session, event_status=None)
    event = await venue_service.create_event(
        session, venue, EventCreateRequest(name="Saturday", starts_at=datetime.now(timezone.utc))
    )
    await session.commit()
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


async def test_close_waits_for_a_move_in_flight(session, session_factory, open_event):
    venue, event = open_event
    claim = await claim_service.create_staff_claim(session, venue, ClaimCreateRequest(**PHONE, store=True))
    await session.commit()
    target = await _position(session, venue, 1)  # A-2; the claim sits at A-1

    async with session_factory() as move_db, session_factory() as close_db:
        await claim_service.move_claim(move_db, venue, claim.id, target.id)  # not committed yet
        closing = asyncio.create_task(_close(close_db, venue, event.id))
        await asyncio.sleep(BLOCK_CHECK_SECONDS)
        assert not closing.done(), "close must wait for the move"

        await move_db.commit()
        await closing

    # Moved before the close, so the close turned it unclaimed, at the position it moved to.
    assert await _statuses(session_factory, event.id) == ["unclaimed"]
    assert await _labels(session_factory, event.id) == ["A-2"]


async def test_a_new_claim_waits_for_a_close_in_flight(session_factory, open_event):
    venue, event = open_event
    data = GuestClaimCreate(venue_id=venue.id, **PHONE)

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


async def test_a_move_waits_for_a_close_in_flight(session, session_factory, open_event):
    venue, event = open_event
    claim = await claim_service.create_staff_claim(session, venue, ClaimCreateRequest(**PHONE, store=True))
    await session.commit()
    target = await _position(session, venue, 1)

    async with session_factory() as close_db, session_factory() as move_db:
        await venue_service.close_event(close_db, venue, event.id)  # not committed yet
        moving = asyncio.create_task(claim_service.move_claim(move_db, venue, claim.id, target.id))
        await asyncio.sleep(BLOCK_CHECK_SECONDS)
        assert not moving.done(), "a move must wait for the close"

        await close_db.commit()
        with pytest.raises(ClaimWrongStateError):
            await moving

    # The move re-read the claim as unclaimed; nothing stored is left in the closed event.
    assert await _statuses(session_factory, event.id) == ["unclaimed"]


# --- Two devices doing the same thing at once: the database rule decides, the loser gets the domain error ---


async def _race(session_factory, first, second):
    """Run `first` uncommitted, start `second` (which blocks on the same row), commit `first`."""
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


async def test_two_stores_at_once_and_the_loser_gets_the_domain_error(session, session_factory, open_event):
    """Both pick the next free position and the unique index decides. The loser must get the domain error:
    the failed flush expires everything the session loaded, so the handler must not touch the session
    (position.label there used to turn this into a PendingRollbackError, i.e. a masked 500)."""
    venue, event = open_event
    first = await claim_service.create_staff_claim(session, venue, ClaimCreateRequest(**PHONE))
    second = await claim_service.create_staff_claim(
        session, venue, ClaimCreateRequest(contact_type="email", contact="b@example.com")
    )
    await session.commit()

    with pytest.raises(PositionOccupiedError, match="A-1 was just taken"):
        await _race(
            session_factory,
            lambda db: claim_service.store_claim(db, venue, first.id, None),
            lambda db: claim_service.store_claim(db, venue, second.id, None),
        )

    assert sorted(await _statuses(session_factory, event.id)) == ["pending", "stored"]


async def test_two_moves_at_once_and_the_loser_gets_the_domain_error(session, session_factory, open_event):
    """Both move onto the same free position and the unique index decides. The loser must get the domain
    error (its except must not touch the session, as in the two-stores race above) and keep its old
    position."""
    venue, event = open_event
    first = await claim_service.create_staff_claim(session, venue, ClaimCreateRequest(**PHONE, store=True))
    second = await claim_service.create_staff_claim(
        session, venue, ClaimCreateRequest(contact_type="email", contact="b@example.com", store=True)
    )
    await session.commit()
    target = await _position(session, venue, 2)  # A-3, the one free position

    with pytest.raises(PositionOccupiedError, match="A-3 was just taken"):
        await _race(
            session_factory,
            lambda db: claim_service.move_claim(db, venue, first.id, target.id),
            lambda db: claim_service.move_claim(db, venue, second.id, target.id),
        )

    assert sorted(await _statuses(session_factory, event.id)) == ["stored", "stored"]
    assert await _labels(session_factory, event.id) == ["A-2", "A-3"]  # the winner keeps A-3, the loser stayed put


async def test_a_move_and_a_store_racing_for_the_same_target(session, session_factory, open_event):
    """Storing onto the position another device is moving onto is the same unique-index decision."""
    venue, event = open_event
    stored = await claim_service.create_staff_claim(session, venue, ClaimCreateRequest(**PHONE, store=True))
    pending = await claim_service.create_staff_claim(
        session, venue, ClaimCreateRequest(contact_type="email", contact="b@example.com")
    )
    await session.commit()
    target = await _position(session, venue, 1)  # A-2, free

    with pytest.raises(PositionOccupiedError, match="A-2 was just taken"):
        await _race(
            session_factory,
            lambda db: claim_service.move_claim(db, venue, stored.id, target.id),
            lambda db: claim_service.store_claim(db, venue, pending.id, target.id),
        )

    # The move won A-2; the losing store rolled back, leaving its claim pending with no position.
    assert sorted(await _statuses(session_factory, event.id)) == ["pending", "stored"]
    assert await _labels(session_factory, event.id) == ["A-2"]


# --- Deleting a draft while another device acts on it: whoever waits sees the row as it is by then ---


async def test_a_draft_deleted_twice_at_once(session_factory, draft):
    venue, event = draft

    with pytest.raises(EventNotFoundError):
        await _race(
            session_factory,
            lambda db: venue_service.delete_event(db, venue, event.id),
            lambda db: venue_service.delete_event(db, venue, event.id),
        )

    assert await _event_status(session_factory, event.id) is None


@pytest.mark.parametrize("change", ["open", "rename"])
async def test_a_change_waits_for_a_delete_in_flight(session_factory, draft, change):
    """Without the lock, the change would update a row that's gone by then (a 500, not a 404)."""
    venue, event = draft
    changes = {
        "open": lambda db: venue_service.open_event(db, venue, event.id),
        "rename": lambda db: venue_service.update_event(db, venue, event.id, EventUpdateRequest(name="Sunday")),
    }

    with pytest.raises(EventNotFoundError):
        await _race(
            session_factory,
            lambda db: venue_service.delete_event(db, venue, event.id),
            changes[change],
        )

    assert await _event_status(session_factory, event.id) is None


async def test_a_delete_waits_for_an_open_in_flight(session_factory, draft):
    venue, event = draft

    with pytest.raises(EventWrongStateError):
        await _race(
            session_factory,
            lambda db: venue_service.open_event(db, venue, event.id),
            lambda db: venue_service.delete_event(db, venue, event.id),
        )

    assert await _event_status(session_factory, event.id) == "open"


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
