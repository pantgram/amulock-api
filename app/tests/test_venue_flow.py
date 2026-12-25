"""The Venue app: events and positions. Everything is scoped to the signed-in venue."""

import uuid

import pytest

from app.tests.conftest import API, auth_headers_for, create_venue

TONIGHT = {"name": "Friday", "startsAt": "2026-11-27T22:00:00+02:00", "offerText": "2-for-1 until midnight"}
PHONE = {"contactType": "phone", "contact": "+30 691 234 5678"}


async def _current(client, headers) -> dict:
    return (await client.get(f"{API}/venue/events/current", headers=headers)).json()


async def _claim(client, headers, **extra) -> dict:
    """A claim in the venue's open event, as the counter creates it."""
    response = await client.post(f"{API}/venue/claims", headers=headers, json={**PHONE, **extra})
    assert response.status_code == 201, response.text
    return response.json()


class TestEvents:
    async def test_current_event(self, client, venue_headers):
        response = await client.get(f"{API}/venue/events/current", headers=venue_headers)

        assert response.status_code == 200
        event = response.json()
        assert event["name"] == "Tonight" and event["status"] == "open" and event["closedAt"] is None
        assert event["openedAt"]

    async def test_create_is_a_draft(self, client, venue_headers):
        response = await client.post(f"{API}/venue/events", headers=venue_headers, json=TONIGHT)

        assert response.status_code == 201
        body = response.json()
        assert body["status"] == "draft" and body["openedAt"] is None
        assert body["offerText"] == "2-for-1 until midnight"
        assert body["startsAt"].startswith("2026-11-27T20:00:00")

    async def test_starts_at_needs_a_timezone(self, client, venue_headers):
        response = await client.post(
            f"{API}/venue/events", headers=venue_headers, json={**TONIGHT, "startsAt": "2026-11-27T22:00:00"}
        )

        assert response.status_code == 422

    async def test_close_then_open_the_next(self, client, venue_headers):
        current = await _current(client, venue_headers)
        draft = (await client.post(f"{API}/venue/events", headers=venue_headers, json=TONIGHT)).json()

        blocked = await client.post(f"{API}/venue/events/{draft['id']}/open", headers=venue_headers)
        assert blocked.status_code == 409 and blocked.json()["error"] == "EventAlreadyOpenError"

        closed = await client.post(f"{API}/venue/events/{current['id']}/close", headers=venue_headers)
        assert closed.status_code == 200
        assert closed.json()["status"] == "closed" and closed.json()["closedAt"]

        opened = await client.post(f"{API}/venue/events/{draft['id']}/open", headers=venue_headers)
        assert opened.status_code == 200
        assert opened.json()["status"] == "open" and opened.json()["openedAt"]

    async def test_close_twice(self, client, venue_headers):
        event_id = (await _current(client, venue_headers))["id"]
        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        response = await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        assert response.status_code == 409
        assert response.json()["error"] == "EventNotOpenError"

    async def test_a_closed_event_without_claims_can_be_reopened(self, client, venue_headers):
        event_id = (await _current(client, venue_headers))["id"]
        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        response = await client.post(f"{API}/venue/events/{event_id}/open", headers=venue_headers)

        assert response.status_code == 200
        event = response.json()
        assert event["status"] == "open" and event["closedAt"] is None and event["openedAt"]
        assert (await _current(client, venue_headers))["id"] == event_id

    async def test_a_closed_event_with_claims_cannot_be_reopened(self, client, venue_headers):
        # Stored, not pending: closing deletes pending claims, and the event would be empty.
        await _claim(client, venue_headers, store=True)
        event_id = (await _current(client, venue_headers))["id"]
        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        response = await client.post(f"{API}/venue/events/{event_id}/open", headers=venue_headers)

        assert response.status_code == 409 and response.json()["error"] == "EventWrongStateError"
        still_closed = await client.get(f"{API}/venue/events/{event_id}", headers=venue_headers)
        assert still_closed.status_code == 200 and still_closed.json()["status"] == "closed"

    async def test_reopening_while_another_event_is_open(self, client, venue_headers):
        """No claims to refuse on, so what refuses is the unique index events_one_open_per_venue."""
        closed_id = (await _current(client, venue_headers))["id"]
        closed = await client.post(f"{API}/venue/events/{closed_id}/close", headers=venue_headers)
        draft = (await client.post(f"{API}/venue/events", headers=venue_headers, json=TONIGHT)).json()
        opened = await client.post(f"{API}/venue/events/{draft['id']}/open", headers=venue_headers)
        assert closed.status_code == 200 and opened.status_code == 200

        response = await client.post(f"{API}/venue/events/{closed_id}/open", headers=venue_headers)

        assert response.status_code == 409 and response.json()["error"] == "EventAlreadyOpenError"
        still_closed = await client.get(f"{API}/venue/events/{closed_id}", headers=venue_headers)
        assert still_closed.json()["status"] == "closed" and still_closed.json()["closedAt"]
        assert (await _current(client, venue_headers))["id"] == draft["id"]

    async def test_delete_a_draft(self, client, venue_headers):
        draft = (await client.post(f"{API}/venue/events", headers=venue_headers, json=TONIGHT)).json()

        response = await client.delete(f"{API}/venue/events/{draft['id']}", headers=venue_headers)

        assert response.status_code == 204 and response.content == b""
        events = (await client.get(f"{API}/venue/events", headers=venue_headers)).json()
        assert draft["id"] not in [e["id"] for e in events]
        gone = await client.get(f"{API}/venue/events/{draft['id']}", headers=venue_headers)
        assert gone.status_code == 404 and gone.json()["error"] == "EventNotFoundError"

    async def test_an_open_event_must_be_closed_before_it_is_deleted(self, client, venue_headers):
        event_id = (await _current(client, venue_headers))["id"]

        response = await client.delete(f"{API}/venue/events/{event_id}", headers=venue_headers)

        assert response.status_code == 409 and response.json()["error"] == "EventWrongStateError"
        assert (await _current(client, venue_headers))["id"] == event_id

    async def test_a_closed_event_without_claims_can_be_deleted(self, client, venue_headers):
        event_id = (await _current(client, venue_headers))["id"]
        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        response = await client.delete(f"{API}/venue/events/{event_id}", headers=venue_headers)

        assert response.status_code == 204 and response.content == b""
        gone = await client.get(f"{API}/venue/events/{event_id}", headers=venue_headers)
        assert gone.status_code == 404 and gone.json()["error"] == "EventNotFoundError"

    async def test_a_closed_event_with_claims_is_kept(self, client, venue_headers):
        # Stored, not pending: closing deletes pending claims, and the event would be empty.
        await _claim(client, venue_headers, store=True)
        event_id = (await _current(client, venue_headers))["id"]
        await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)

        response = await client.delete(f"{API}/venue/events/{event_id}", headers=venue_headers)

        assert response.status_code == 409 and response.json()["error"] == "EventWrongStateError"
        kept = await client.get(f"{API}/venue/events/{event_id}", headers=venue_headers)
        assert kept.status_code == 200 and kept.json()["status"] == "closed"

    @pytest.mark.parametrize(("method", "suffix"), [("post", "/open"), ("delete", "")], ids=["open", "delete"])
    async def test_collected_claims_count_too(self, client, venue_headers, method, suffix):
        """A collected claim is long over, but it still holds the guest's contact."""
        claim = await _claim(client, venue_headers, store=True)
        collected = await client.post(f"{API}/venue/claims/{claim['id']}/collect", headers=venue_headers)
        event_id = (await _current(client, venue_headers))["id"]
        closed = await client.post(f"{API}/venue/events/{event_id}/close", headers=venue_headers)
        assert collected.status_code == 200 and collected.json()["status"] == "collected"
        assert closed.status_code == 200

        response = await getattr(client, method)(f"{API}/venue/events/{event_id}{suffix}", headers=venue_headers)

        assert response.status_code == 409 and response.json()["error"] == "EventWrongStateError"
        kept = await client.get(f"{API}/venue/events/{event_id}", headers=venue_headers)
        assert kept.status_code == 200 and kept.json()["status"] == "closed"

    async def test_another_venues_draft_survives_a_delete(self, client, session, venue_headers):
        other = await create_venue(session, name="Other Club")
        other_headers = auth_headers_for(other)
        draft = (await client.post(f"{API}/venue/events", headers=other_headers, json=TONIGHT)).json()

        response = await client.delete(f"{API}/venue/events/{draft['id']}", headers=venue_headers)

        assert response.status_code == 404 and response.json()["error"] == "EventNotFoundError"
        assert (await client.get(f"{API}/venue/events/{draft['id']}", headers=other_headers)).status_code == 200

    async def test_deleting_an_unknown_event(self, client, venue_headers):
        response = await client.delete(f"{API}/venue/events/{uuid.uuid4()}", headers=venue_headers)

        assert response.status_code == 404 and response.json()["error"] == "EventNotFoundError"

    async def test_name_is_trimmed_and_cannot_be_blank(self, client, venue_headers):
        created = await client.post(f"{API}/venue/events", headers=venue_headers, json={**TONIGHT, "name": " Friday "})
        blank = await client.post(f"{API}/venue/events", headers=venue_headers, json={**TONIGHT, "name": "   "})
        renamed = await client.patch(
            f"{API}/venue/events/{created.json()['id']}", headers=venue_headers, json={"name": "   "}
        )

        assert created.status_code == 201 and created.json()["name"] == "Friday"
        assert blank.status_code == 422 and blank.json()["details"][0]["path"] == "name"
        assert renamed.status_code == 422

    async def test_update(self, client, venue_headers):
        event_id = (await _current(client, venue_headers))["id"]

        response = await client.patch(
            f"{API}/venue/events/{event_id}", headers=venue_headers, json={"offerText": "Free shots"}
        )

        assert response.status_code == 200
        assert response.json()["offerText"] == "Free shots" and response.json()["name"] == "Tonight"
        cleared = await client.patch(f"{API}/venue/events/{event_id}", headers=venue_headers, json={"offerText": None})
        assert cleared.json()["offerText"] is None

    async def test_list_newest_first(self, client, venue_headers):
        await client.post(
            f"{API}/venue/events", headers=venue_headers, json={**TONIGHT, "startsAt": "2099-01-01T00:00Z"}
        )

        events = (await client.get(f"{API}/venue/events", headers=venue_headers)).json()

        assert [e["name"] for e in events] == ["Friday", "Tonight"]

    async def test_list_order_is_stable_for_equal_starts_at(self, client, venue_headers):
        current = await _current(client, venue_headers)
        await client.post(
            f"{API}/venue/events", headers=venue_headers, json={"name": "Same start", "startsAt": current["startsAt"]}
        )

        first = (await client.get(f"{API}/venue/events", headers=venue_headers)).json()
        second = (await client.get(f"{API}/venue/events", headers=venue_headers)).json()

        assert len(first) == 2 and first[0]["startsAt"] == first[1]["startsAt"]
        assert [e["id"] for e in second] == [e["id"] for e in first]

    async def test_list_events_pagination(self, client, venue_headers):
        for _ in range(20):  # 21 with the fixture's open event
            await client.post(f"{API}/venue/events", headers=venue_headers, json=TONIGHT)

        default_page = (await client.get(f"{API}/venue/events", headers=venue_headers)).json()
        page_two = (await client.get(f"{API}/venue/events?page=2", headers=venue_headers)).json()
        too_big = await client.get(f"{API}/venue/events?pageSize=101", headers=venue_headers)

        assert len(default_page) == 20
        assert len(page_two) == 1  # a short page is the last page
        assert too_big.status_code == 422

    async def test_another_venues_event_is_hidden(self, client, session, venue_headers):
        other = await create_venue(session, name="Other Club")
        theirs = await _current(client, auth_headers_for(other))

        for method, suffix in (("get", ""), ("post", "/close")):
            response = await getattr(client, method)(
                f"{API}/venue/events/{theirs['id']}{suffix}", headers=venue_headers
            )
            assert response.status_code == 404 and response.json()["error"] == "EventNotFoundError"
        assert (await _current(client, auth_headers_for(other)))["status"] == "open"

    async def test_requires_venue_login(self, client):
        created = await client.post(f"{API}/venue/events", json=TONIGHT)
        deleted = await client.delete(f"{API}/venue/events/{uuid.uuid4()}")

        assert created.status_code == 401 and deleted.status_code == 401


class TestPositions:
    async def test_ordered_by_zone_then_number(self, client, session):
        venue = await create_venue(session, zones=("B", "A"), positions_per_zone=2)

        positions = (await client.get(f"{API}/venue/positions", headers=auth_headers_for(venue))).json()

        assert [p["label"] for p in positions] == ["A-1", "A-2", "B-1", "B-2"]
        assert set(positions[0]) == {"id", "zone", "number", "label", "isActive"}

    async def test_only_the_venues_own_positions(self, client, session, venue_headers):
        await create_venue(session, name="Other Club", positions_per_zone=5)

        positions = (await client.get(f"{API}/venue/positions", headers=venue_headers)).json()

        assert len(positions) == 3

    async def test_create_a_range_without_zone(self, client, venue_headers):
        response = await client.post(
            f"{API}/venue/positions", headers=venue_headers, json={"fromNumber": 1, "toNumber": 3}
        )

        assert response.status_code == 201
        assert [p["label"] for p in response.json()] == ["1", "2", "3"]

    async def test_create_overlapping_range(self, client, venue_headers):
        response = await client.post(
            f"{API}/venue/positions", headers=venue_headers, json={"zone": "A", "fromNumber": 3, "toNumber": 5}
        )

        assert response.status_code == 409
        assert response.json() == {"error": "PositionAlreadyExistsError", "message": "Position A-3 already exists"}

    async def test_numbers_over_9999_are_rejected(self, client, venue_headers):
        """fromNumber and toNumber are capped at 9999, so a typo (10000) can't create a stray range."""
        for numbers in ({"fromNumber": 10000}, {"fromNumber": 1, "toNumber": 10000}):
            response = await client.post(f"{API}/venue/positions", headers=venue_headers, json={"zone": "B", **numbers})

            assert response.status_code == 422
            assert response.json()["error"] == "ValidationError"

    async def test_deactivate(self, client, venue_headers):
        position = (await client.get(f"{API}/venue/positions", headers=venue_headers)).json()[0]

        response = await client.patch(
            f"{API}/venue/positions/{position['id']}", headers=venue_headers, json={"isActive": False}
        )

        assert response.status_code == 200 and response.json()["isActive"] is False
