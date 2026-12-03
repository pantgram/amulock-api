# Plan: `OwnedEvent` dependency for `/venue/events/{event_id}` routes

## Context
Today each event route passes `(venue, event_id)` to its service, and the service calls `get_event` to load the event and check that it belongs to the venue. The user wants a dependency that does that check before the route runs, so services take an already-checked `Event`. This is for tidiness only: it runs the same single `WHERE id AND venue_id` query, just earlier. Claim routes (`/claims/{claim_id}`, ...) keep their claim → event join because their paths have no event_id.

## Changes

### 1. New `app/dependencies/event.py`
```python
async def get_owned_event(event_id: uuid.UUID, venue: CurrentVenue, db: DbSession) -> Event:
    """The current venue's event from the path. Errors: EventNotFoundError (also for another venue's event)."""
    return await venue_service.get_event(db, venue, event_id)


OwnedEvent = Annotated[Event, Depends(get_owned_event)]
```
- Reuses `venue_service.get_event` (`app/services/venue.py:74`), so the 404 behaviour stays the same.
- Uses `DbSession` (not bare `Depends(get_db)`), as AGENTS.md requires. FastAPI caches dependencies per request, so the route and the dependency share one session.
- The path parameter is still named `event_id`, so the OpenAPI docs don't change.

### 2. Routes in `app/api/v1/venue.py`
Use `event: OwnedEvent` in place of `event_id` + `venue` in:
- `GET /events/{event_id}`: returns `event`; no service call.
- `PATCH /events/{event_id}`: `venue_service.update_event(db, event, data)`
- `POST /events/{event_id}/open`: `venue_service.open_event(db, event)`
- `GET /events/{event_id}/claims`: `claim_service.list_event_claims(db, event, claim_status)`

**Close stays as it is**: `close_event(db, venue, event_id)` must load the event `FOR UPDATE` (lock order: event before claims). A dependency would load the event once without the lock and then again with it.

### 3. Service signatures
- `app/services/venue.py`
  - `update_event(db, event, data)`: drop the `get_event` call.
  - `open_event(db, event)`: drop the `get_event` call; use `find_open_event(db, event.venue_id)`.
  - Docstrings: remove `EventNotFoundError` from the errors these raise.
- `app/services/claim.py`
  - `list_event_claims(db, event, status)`: drop the ownership `select(Event.id)` check; filter on `Claim.event_id == event.id`. Keep `_venue_claims()` so `contains_eager(Claim.event)` and `selectinload(Claim.position)` stay for serialization.

### 4. Tests
- `app/tests/test_concurrency.py:112-113` calls `venue_service.open_event(db, venue, id)` directly. Change it to load the event in the same session first: `lambda db: _open(db, venue, id)`, with a helper that calls `get_event` and then `open_event(db, event)`.
- The existing HTTP tests (`test_another_venues_event_is_hidden` in `test_venue_flow.py:102`, ...) already cover the 404 for another venue's event through the routes. No new tests are needed.

### 5. Docs
In AGENTS.md "Architecture" / "Auth": routes that take `{event_id}` inject `event: OwnedEvent` (from `app/dependencies/event.py`), except close, which needs `FOR UPDATE`.

## Verification
```bash
docker compose up -d db-test
uv run ruff check . && uv run ruff format --check .
uv run pytest
```
Check `/docs` (`uv run uvicorn app.main:app --port 5000`): the event routes still show an `event_id` path parameter.
