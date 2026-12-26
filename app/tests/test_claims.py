"""Drop-off and pickup in the Venue app, and the guest's side of a claim."""

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import update

from app.models import Claim
from app.tests.conftest import API, auth_headers_for, create_venue

PHONE = {"contactType": "phone", "contact": "+30 691 234 5678"}


async def _staff_claim(client, headers, **extra) -> dict:
    response = await client.post(f"{API}/venue/claims", headers=headers, json={**PHONE, **extra})
    assert response.status_code == 201, response.text
    return response.json()


async def _positions(client, headers) -> list[dict]:
    return (await client.get(f"{API}/venue/positions", headers=headers)).json()


async def _current_event_id(client, headers) -> str:
    return (await client.get(f"{API}/venue/events/current", headers=headers)).json()["id"]


async def _guest_claim(client, venue, **extra) -> dict:
    response = await client.post(f"{API}/guest/claims", json={"venueId": str(venue.id), **PHONE, **extra})
    assert response.status_code == 201, response.text
    return response.json()


class TestStaffClaims:
    async def test_create_is_pending_with_masked_contact(self, client, venue_headers):
        claim = await _staff_claim(client, venue_headers, note="Red coat")

        assert claim["status"] == "pending" and claim["source"] == "staff"
        assert claim["position"] is None and claim["note"] == "Red coat"
        assert claim["contactHint"] == "+30••••••5678"
        assert "guestToken" not in claim and "contact" not in claim

    async def test_store_picks_the_next_free_position(self, client, venue_headers):
        first = await _staff_claim(client, venue_headers, store=True)
        second = await _staff_claim(client, venue_headers)

        stored = await client.post(f"{API}/venue/claims/{second['id']}/store", headers=venue_headers, json={})

        assert first["status"] == "stored" and first["position"]["label"] == "A-1" and first["storedAt"]
        assert stored.status_code == 200 and stored.json()["position"]["label"] == "A-2"

    async def test_store_at_a_chosen_position(self, client, venue_headers):
        target = (await _positions(client, venue_headers))[2]

        claim = await _staff_claim(client, venue_headers, positionId=target["id"])

        assert claim["status"] == "stored" and claim["position"]["label"] == "A-3"

    async def test_occupied_position(self, client, venue_headers):
        target = (await _positions(client, venue_headers))[0]
        await _staff_claim(client, venue_headers, positionId=target["id"])
        claim = await _staff_claim(client, venue_headers)

        response = await client.post(
            f"{API}/venue/claims/{claim['id']}/store", headers=venue_headers, json={"positionId": target["id"]}
        )

        assert response.status_code == 409 and response.json()["error"] == "PositionOccupiedError"

    async def test_inactive_and_foreign_positions_are_not_found(self, client, session, venue_headers):
        mine = (await _positions(client, venue_headers))[0]
        await client.patch(f"{API}/venue/positions/{mine['id']}", headers=venue_headers, json={"isActive": False})
        other = await create_venue(session, name="Other Club")
        theirs = (await _positions(client, auth_headers_for(other)))[1]
        claim = await _staff_claim(client, venue_headers)

        for position_id in (mine["id"], theirs["id"]):
            response = await client.post(
                f"{API}/venue/claims/{claim['id']}/store", headers=venue_headers, json={"positionId": position_id}
            )
            assert response.status_code == 404 and response.json()["error"] == "PositionNotFoundError"

    async def test_no_free_position(self, client, venue_headers):
        for _ in range(3):
            await _staff_claim(client, venue_headers, store=True)
        claim = await _staff_claim(client, venue_headers)

        response = await client.post(f"{API}/venue/claims/{claim['id']}/store", headers=venue_headers, json={})

        assert response.status_code == 409 and response.json()["error"] == "NoFreePositionError"

    async def test_collect_frees_the_position(self, client, venue_headers):
        claim = await _staff_claim(client, venue_headers, store=True)

        collected = await client.post(f"{API}/venue/claims/{claim['id']}/collect", headers=venue_headers)
        again = await _staff_claim(client, venue_headers, store=True)

        assert collected.status_code == 200
        assert collected.json()["status"] == "collected" and collected.json()["collectedAt"]
        assert again["position"]["label"] == "A-1"

    @pytest.mark.parametrize(("store", "action"), [(False, "collect"), (True, "store")])
    async def test_wrong_state(self, client, venue_headers, store, action):
        claim = await _staff_claim(client, venue_headers, store=store)

        response = await client.post(f"{API}/venue/claims/{claim['id']}/{action}", headers=venue_headers, json={})

        assert response.status_code == 409 and response.json()["error"] == "ClaimWrongStateError"

    async def test_requires_an_open_event(self, client, session):
        venue = await create_venue(session, event_status=None)

        response = await client.post(f"{API}/venue/claims", headers=auth_headers_for(venue), json=PHONE)

        assert response.status_code == 409 and response.json()["error"] == "EventNotOpenError"

    async def test_invalid_contact(self, client, venue_headers):
        response = await client.post(
            f"{API}/venue/claims", headers=venue_headers, json={"contactType": "email", "contact": "not-an-email"}
        )

        assert response.status_code == 422 and response.json()["details"][0]["path"] == "contact"

    async def test_closing_the_event(self, client, venue_headers):
        stored = await _staff_claim(client, venue_headers, store=True)
        pending = await _staff_claim(client, venue_headers)
        event_id = await _current_event_id(client, venue_headers)

        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        claims = (await client.get(f"{API}/venue/claims?eventId={event_id}", headers=venue_headers)).json()
        assert {c["id"]: c["status"] for c in claims} == {stored["id"]: "unclaimed"}
        gone = await client.get(f"{API}/venue/claims/{pending['id']}", headers=venue_headers)
        assert gone.status_code == 404 and gone.json()["error"] == "ClaimNotFoundError"
        late = await client.post(f"{API}/venue/claims/{stored['id']}/collect", headers=venue_headers)
        assert late.status_code == 200 and late.json()["status"] == "collected"

    async def test_list_filters_by_status(self, client, venue_headers):
        stored = await _staff_claim(client, venue_headers, store=True)
        await _staff_claim(client, venue_headers)
        event_id = await _current_event_id(client, venue_headers)

        claims = (
            await client.get(f"{API}/venue/claims?eventId={event_id}&status=stored", headers=venue_headers)
        ).json()

        assert [c["id"] for c in claims] == [stored["id"]]

    async def test_search_by_contact(self, client, session, venue_headers):
        mine = await _staff_claim(client, venue_headers)
        await _staff_claim(client, venue_headers, contactType="email", contact="someone@example.com")
        other = await create_venue(session, name="Other Club")
        await _staff_claim(client, auth_headers_for(other))

        response = await client.post(
            f"{API}/venue/claims/search",
            headers=venue_headers,
            json={"contactType": "phone", "contact": "+306912345678"},
        )

        assert response.status_code == 200
        assert [c["id"] for c in response.json()] == [mine["id"]]

    async def test_another_venues_claim_is_hidden(self, client, session, venue_headers):
        other = await create_venue(session, name="Other Club")
        theirs = await _staff_claim(client, auth_headers_for(other))

        for method, suffix in (("get", ""), ("post", "/collect")):
            response = await getattr(client, method)(
                f"{API}/venue/claims/{theirs['id']}{suffix}", headers=venue_headers
            )
            assert response.status_code == 404 and response.json()["error"] == "ClaimNotFoundError"


class TestMoveClaims:
    async def test_move_frees_the_old_position(self, client, venue_headers):
        first = await _staff_claim(client, venue_headers, store=True)
        await _staff_claim(client, venue_headers, store=True)
        target = (await _positions(client, venue_headers))[2]

        moved = await client.post(
            f"{API}/venue/claims/{first['id']}/move", headers=venue_headers, json={"positionId": target["id"]}
        )
        again = await _staff_claim(client, venue_headers, store=True)

        assert moved.status_code == 200
        assert moved.json()["status"] == "stored" and moved.json()["position"]["label"] == "A-3"
        assert moved.json()["storedAt"] == first["storedAt"]  # it records when, not where
        assert again["position"]["label"] == "A-1"  # the move freed the old position

    async def test_same_position_is_a_no_op(self, client, venue_headers):
        claim = await _staff_claim(client, venue_headers, store=True)

        moved = await client.post(
            f"{API}/venue/claims/{claim['id']}/move",
            headers=venue_headers,
            json={"positionId": claim["position"]["id"]},
        )

        assert moved.status_code == 200
        assert moved.json()["position"]["label"] == claim["position"]["label"]
        assert moved.json()["storedAt"] == claim["storedAt"]

    async def test_occupied_target(self, client, venue_headers):
        claim = await _staff_claim(client, venue_headers, store=True)
        other = await _staff_claim(client, venue_headers, store=True)

        response = await client.post(
            f"{API}/venue/claims/{claim['id']}/move",
            headers=venue_headers,
            json={"positionId": other["position"]["id"]},
        )

        assert response.status_code == 409 and response.json()["error"] == "PositionOccupiedError"

    @pytest.mark.parametrize(("store", "then"), [(False, ""), (True, "collect"), (True, "close")])
    async def test_wrong_state(self, client, venue_headers, store, then):
        claim = await _staff_claim(client, venue_headers, store=store)
        if then == "collect":
            await client.post(f"{API}/venue/claims/{claim['id']}/collect", headers=venue_headers)
        elif then == "close":
            event_id = await _current_event_id(client, venue_headers)
            await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)
        target = (await _positions(client, venue_headers))[2]

        response = await client.post(
            f"{API}/venue/claims/{claim['id']}/move", headers=venue_headers, json={"positionId": target["id"]}
        )

        assert response.status_code == 409 and response.json()["error"] == "ClaimWrongStateError"

    async def test_inactive_and_foreign_positions_are_not_found(self, client, session, venue_headers):
        claim = await _staff_claim(client, venue_headers, store=True)
        mine = (await _positions(client, venue_headers))[2]
        await client.patch(f"{API}/venue/positions/{mine['id']}", headers=venue_headers, json={"isActive": False})
        other = await create_venue(session, name="Other Club")
        theirs = (await _positions(client, auth_headers_for(other)))[1]

        for position_id in (mine["id"], theirs["id"]):
            response = await client.post(
                f"{API}/venue/claims/{claim['id']}/move", headers=venue_headers, json={"positionId": position_id}
            )
            assert response.status_code == 404 and response.json()["error"] == "PositionNotFoundError"

    async def test_another_venues_claim_is_hidden(self, client, session, venue_headers):
        other = await create_venue(session, name="Other Club")
        theirs = await _staff_claim(client, auth_headers_for(other))
        mine = (await _positions(client, venue_headers))[0]

        response = await client.post(
            f"{API}/venue/claims/{theirs['id']}/move", headers=venue_headers, json={"positionId": mine["id"]}
        )

        assert response.status_code == 404 and response.json()["error"] == "ClaimNotFoundError"


class TestListClaims:
    async def test_no_event_id_is_scoped_to_the_venue(self, client, session, venue_headers):
        """Regression: without eventId the list is still the caller's, never every venue's claims."""
        mine = await _staff_claim(client, venue_headers)
        other = await create_venue(session, name="Other Club")
        await _staff_claim(client, auth_headers_for(other))

        claims = (await client.get(f"{API}/venue/claims", headers=venue_headers)).json()

        assert [c["id"] for c in claims] == [mine["id"]]

    async def test_foreign_event_id_is_404(self, client, session, venue_headers):
        other = await create_venue(session, name="Other Club")
        theirs = await _current_event_id(client, auth_headers_for(other))

        for event_id in (theirs, str(uuid.uuid4())):
            response = await client.get(f"{API}/venue/claims?eventId={event_id}", headers=venue_headers)
            assert response.status_code == 404 and response.json()["error"] == "EventNotFoundError"

    async def test_pagination(self, client, venue_headers):
        first, second, third = [await _staff_claim(client, venue_headers) for _ in range(3)]

        page1 = (await client.get(f"{API}/venue/claims?page=1&pageSize=2", headers=venue_headers)).json()
        page2 = (await client.get(f"{API}/venue/claims?page=2&pageSize=2", headers=venue_headers)).json()
        page3 = (await client.get(f"{API}/venue/claims?page=3&pageSize=2", headers=venue_headers)).json()

        assert [c["id"] for c in page1] == [third["id"], second["id"]]  # newest first
        assert [c["id"] for c in page2] == [first["id"]]  # a short page is the last page
        assert page3 == []

        for query in ("page=0", "pageSize=0", "pageSize=101"):
            response = await client.get(f"{API}/venue/claims?{query}", headers=venue_headers)
            assert response.status_code == 422

    async def test_filters(self, client, venue, venue_headers):
        stored = await _staff_claim(client, venue_headers, store=True)
        guest_token = (await _guest_claim(client, venue))["guestToken"]
        guest = (await client.get(f"{API}/venue/claims/by-token/{guest_token}", headers=venue_headers)).json()

        by_status = (await client.get(f"{API}/venue/claims?status=stored", headers=venue_headers)).json()
        by_source = (await client.get(f"{API}/venue/claims?source=guest", headers=venue_headers)).json()

        assert [c["id"] for c in by_status] == [stored["id"]]
        assert [c["id"] for c in by_source] == [guest["id"]]

        for param in ("status", "source"):
            response = await client.get(f"{API}/venue/claims?{param}=whatever", headers=venue_headers)
            assert response.status_code == 422

    async def test_sorting(self, client, venue_headers):
        first = await _staff_claim(client, venue_headers, store=True)
        second = await _staff_claim(client, venue_headers, store=True)
        pending = await _staff_claim(client, venue_headers)

        default = (await client.get(f"{API}/venue/claims", headers=venue_headers)).json()
        oldest_first = (await client.get(f"{API}/venue/claims?sortOrder=asc", headers=venue_headers)).json()
        by_stored = (
            await client.get(f"{API}/venue/claims?sortBy=storedAt&sortOrder=desc", headers=venue_headers)
        ).json()

        assert [c["id"] for c in default] == [pending["id"], second["id"], first["id"]]
        assert [c["id"] for c in oldest_first] == [first["id"], second["id"], pending["id"]]
        assert [c["id"] for c in by_stored] == [second["id"], first["id"], pending["id"]]  # never-stored last

    async def test_sort_tiebreak_is_stable(self, client, session, venue_headers):
        """Two claims with the same created_at (set directly, not the server default): the id tiebreak
        walks a pageSize=1 pagination exactly once, in id order."""
        first = await _staff_claim(client, venue_headers)
        second = await _staff_claim(client, venue_headers)
        tied = datetime.now(timezone.utc)
        await session.execute(
            update(Claim).where(Claim.id.in_((uuid.UUID(first["id"]), uuid.UUID(second["id"])))).values(created_at=tied)
        )
        await session.commit()

        seen = []
        for page in (1, 2, 3):
            response = await client.get(
                f"{API}/venue/claims?page={page}&pageSize=1&sortOrder=asc", headers=venue_headers
            )
            seen += [c["id"] for c in response.json()]

        assert seen == sorted((first["id"], second["id"]))


class TestGuestClaims:
    async def test_venue(self, client, venue):
        response = await client.get(f"{API}/guest/venues/{venue.venue_token}")

        assert response.status_code == 200
        assert response.json()["venueName"] == "Demo Club" and response.json()["event"]["name"] == "Tonight"

    async def test_venue_when_closed(self, client, session):
        venue = await create_venue(session, event_status="draft")

        response = await client.get(f"{API}/guest/venues/{venue.venue_token}")

        assert response.status_code == 200 and response.json()["event"] is None

    async def test_unknown_venue(self, client):
        response = await client.post(f"{API}/guest/claims", json={"venueId": str(uuid.uuid4()), **PHONE})

        assert response.status_code == 409 and response.json()["error"] == "EventNotOpenError"

    async def test_drop_off_and_pickup(self, client, venue, venue_headers):
        claim = await _guest_claim(client, venue)
        assert claim["status"] == "pending" and claim["guestToken"].startswith("c_")
        assert set(claim) == {"guestToken", "status", "createdAt", "eventId"}

        scanned = await client.get(f"{API}/venue/claims/by-token/{claim['guestToken']}", headers=venue_headers)
        assert scanned.status_code == 200 and scanned.json()["source"] == "guest"
        claim_id = scanned.json()["id"]
        await client.post(f"{API}/venue/claims/{claim_id}/store", headers=venue_headers, json={})
        assert (await client.get(f"{API}/guest/claims/{claim['guestToken']}")).json()["status"] == "stored"

        await client.post(f"{API}/venue/claims/{claim_id}/collect", headers=venue_headers)
        assert (await client.get(f"{API}/guest/claims/{claim['guestToken']}")).json()["status"] == "collected"

    async def test_closing_the_event_deletes_a_pending_claim(self, client, venue, venue_headers):
        claim = await _guest_claim(client, venue)
        event_id = await _current_event_id(client, venue_headers)

        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        response = await client.get(f"{API}/guest/claims/{claim['guestToken']}")
        assert response.status_code == 404 and response.json()["error"] == "ClaimNotFoundError"

    async def test_unknown_claim(self, client):
        response = await client.get(f"{API}/guest/claims/c_{'b' * 22}")

        assert response.status_code == 404 and response.json()["error"] == "ClaimNotFoundError"

    async def test_another_venue_cannot_scan_it(self, client, session, venue):
        claim = await _guest_claim(client, venue)
        other = await create_venue(session, name="Other Club")

        response = await client.get(
            f"{API}/venue/claims/by-token/{claim['guestToken']}", headers=auth_headers_for(other)
        )

        assert response.status_code == 404


class TestGuestRateLimit:
    async def test_limit_comes_from_settings(self, client, venue, monkeypatch):
        from app.config.limiter import limiter
        from app.config.settings import settings

        monkeypatch.setattr(limiter, "enabled", True)
        monkeypatch.setattr(settings, "guest_claim_rate_limit", "2/minute")
        limiter.reset()
        body = {"venueId": str(venue.id), **PHONE}

        codes = [(await client.post(f"{API}/guest/claims", json=body)).status_code for _ in range(3)]
        limited = await client.post(f"{API}/guest/claims", json=body)
        limiter.reset()

        assert codes == [201, 201, 429]
        assert limited.json()["error"] == "RateLimitedError"

    async def test_venue_read_limit_comes_from_settings(self, client, venue, monkeypatch):
        from app.config.limiter import limiter
        from app.config.settings import settings

        monkeypatch.setattr(limiter, "enabled", True)
        monkeypatch.setattr(settings, "guest_read_rate_limit", "2/minute")
        limiter.reset()
        url = f"{API}/guest/venues/{venue.venue_token}"

        codes = [(await client.get(url)).status_code for _ in range(3)]
        limited = await client.get(url)
        limiter.reset()

        assert codes == [200, 200, 429]
        assert limited.json()["error"] == "RateLimitedError"

    async def test_claim_read_limit_comes_from_settings(self, client, venue, monkeypatch):
        from app.config.limiter import limiter
        from app.config.settings import settings

        monkeypatch.setattr(limiter, "enabled", True)
        monkeypatch.setattr(settings, "guest_read_rate_limit", "2/minute")
        limiter.reset()
        claim = await _guest_claim(client, venue)

        codes = [(await client.get(f"{API}/guest/claims/{claim['guestToken']}")).status_code for _ in range(3)]
        limited = await client.get(f"{API}/guest/claims/{claim['guestToken']}")
        limiter.reset()

        assert codes == [200, 200, 429]
        assert limited.json()["error"] == "RateLimitedError"


class TestVenueRateLimit:
    async def test_limit_comes_from_settings(self, client, venue_headers, monkeypatch):
        from app.config.limiter import limiter
        from app.config.settings import settings

        monkeypatch.setattr(limiter, "enabled", True)
        monkeypatch.setattr(settings, "venue_rate_limit", "2/minute")
        limiter.reset()

        codes = [(await client.get(f"{API}/venue/me", headers=venue_headers)).status_code for _ in range(3)]
        limited = await client.get(f"{API}/venue/me", headers=venue_headers)
        limiter.reset()

        assert codes == [200, 200, 429]
        assert limited.json()["error"] == "RateLimitedError"
