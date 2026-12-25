# Amulock API

REST API for Amulock, the digital cloakroom: the backend for the Guest app (claims opened from the venue QR) and the Venue app (events, positions, drop-off and pickup).

Built with **FastAPI**, **SQLAlchemy 2.0 (async)** and **PostgreSQL**, with **Clerk** for Venue app sign-in. Packaged with [uv](https://docs.astral.sh/uv/), Dockerized, and covered by an async pytest suite.

## Features

- **Events** — draft → open → closed; at most one open event per venue, with an optional offer shown to guests; drafts can be deleted, and a closed event can be reopened or deleted while it holds no claims
- **Positions** — the venue's numbered spots (`B-12`, or just `12`), created in ranges, activated or deactivated
- **Claims** — guests open one from the venue QR (or staff create it), staff store it at the next free position and hand it back at pickup; closing an event marks leftovers as unclaimed
- **Guest contacts** — phone or email, encrypted at rest, searchable by keyed hash, only ever shown masked
- **Venues** — one Clerk account per venue; every query is scoped to it; a leaked venue QR can be revoked by rotating its token
- **Venue accounts** — created and removed by a Svix-signed Clerk webhook (`user.created`, `user.deleted`)
- **Cross-cutting** — camelCase JSON, consistent `{"error", "message"}` errors, a 64 KiB request body limit (413 in the same format), CORS, rate-limited guest endpoints (writes 120/min, reads 600/min per client IP), request IDs and JSON logs

Out of scope for now: staff users and roles, an Admin app, plans and billing, notifications.

## Tech Stack

| Layer | Choice |
|---|---|
| Framework | FastAPI |
| ORM | SQLAlchemy 2.0 (async) + Alembic migrations |
| Database | PostgreSQL (asyncpg) |
| Validation | Pydantic v2 + pydantic-settings |
| Auth | Clerk (`clerk-backend-api` SDK) |
| Tooling | uv, ruff, pytest + pytest-asyncio |

## Getting Started

### Prerequisites

- Python ≥ 3.12
- [uv](https://docs.astral.sh/uv/)
- PostgreSQL (local or hosted, e.g. Neon)
- Docker, for the test database
- A Clerk application

### Installation

```bash
git clone <repository-url>
cd amulock-api
uv sync
cp .env.example .env      # set DATABASE_URL, CLERK_SECRET_KEY and CONTACT_SECRET_KEY
```

### Running

```bash
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --port 5000
```

The API is served at `http://localhost:5000/api/v1`, with interactive docs at `/docs`.

Venue accounts come from Clerk. Point a Clerk webhook (`user.created`, `user.deleted`) at
`/api/v1/webhooks/clerk` and set `CLERK_WEBHOOK_SECRET`; creating a user under **Users** in the Clerk
dashboard then creates an empty venue for it. To give that venue demo data and call it without the Venue app:

```bash
uv run python -m scripts.seed --clerk-user-id user_xxx          # positions A-1..B-20 and an open event
TOKEN=$(uv run python -m scripts.clerk_token --clerk-user-id user_xxx)   # dev instances only
curl -H "Authorization: Bearer $TOKEN" http://localhost:5000/api/v1/venue/me
```

Or run everything in containers: `docker compose up --build`.

### Testing

```bash
docker compose up -d db-test   # throwaway Postgres on localhost:5433
uv run pytest
```

Tests run on Postgres with fake Clerk tokens, so no Clerk keys are needed. To use another database, set
`TEST_DATABASE_URL` (its name must end in `_test`; it is wiped):

```bash
TEST_DATABASE_URL=postgresql+asyncpg://amulock:amulock@localhost:5432/amulock_test uv run pytest
```

### Production

Set every variable explicitly in production (`NODE_ENV="production"`): `DATABASE_URL`, `CORS_ORIGINS`,
`CLERK_SECRET_KEY`, `CLERK_AUTHORIZED_PARTIES`, `CLERK_WEBHOOK_SECRET`, `CONTACT_SECRET_KEY`, and
`FORWARDED_ALLOW_IPS` behind a reverse proxy. Missing required vars stop the boot — and so does a
`CLERK_WEBHOOK_SECRET` that isn't a valid `whsec_…` value. The development `CORS_ORIGINS` and
`CLERK_AUTHORIZED_PARTIES` defaults fail closed — they reject every browser origin and Clerk token — so a
deploy on the defaults looks like an outage. What doesn't fail closed is warned about at startup: those
defaults, an empty `CLERK_AUTHORIZED_PARTIES` (no `azp` check), an empty `CLERK_WEBHOOK_SECRET` (every
delivery rejected), a short `CONTACT_SECRET_KEY`, and a `DATABASE_URL` with `sslmode=require` but no
`DATABASE_SSL_ROOT_CERT` (encrypted, but the server certificate is never checked).

Two database settings are safe by default:

- `DB_COMMAND_TIMEOUT` (15s; `0` disables it) — asyncpg cancels any command that runs longer, so a
  stuck query fails its request as a masked 500 with the request ID instead of pinning a worker.
  Alembic builds its own engine, so long DDL in migrations is never killed.
- `DATABASE_SSL_ROOT_CERT` (empty) — a PEM CA bundle path for verified TLS (certificate chain and
  hostname, i.e. verify-full). When set it overrides any `?sslmode=` in `DATABASE_URL`; empty means
  the URL decides, which is what the `sslmode=require` warning above is about.

## API

| Method | Path | Auth |
|---|---|---|
| GET | `/api/v1/health` | — |
| GET | `/api/v1/health/ready` | — |
| GET | `/api/v1/guest/venues/{venueToken}` | — |
| POST | `/api/v1/guest/claims` | — |
| GET | `/api/v1/guest/claims/{guestToken}` | — |
| GET, PATCH | `/api/v1/venue/me` | Clerk |
| POST | `/api/v1/venue/me/rotate-token` | Clerk |
| GET, POST | `/api/v1/venue/events` | Clerk |
| GET | `/api/v1/venue/events/current` | Clerk |
| GET, PATCH, DELETE | `/api/v1/venue/events/{eventId}` | Clerk |
| POST | `/api/v1/venue/events/{eventId}/open`, `/close` | Clerk |
| GET | `/api/v1/venue/claims?eventId=&status=&source=&page=&pageSize=&sortBy=&sortOrder=` | Clerk |
| GET, POST | `/api/v1/venue/positions` | Clerk |
| PATCH | `/api/v1/venue/positions/{positionId}` | Clerk |
| POST | `/api/v1/venue/claims` | Clerk |
| POST | `/api/v1/venue/claims/search` | Clerk |
| GET | `/api/v1/venue/claims/by-token/{guestToken}` | Clerk |
| GET | `/api/v1/venue/claims/{claimId}` | Clerk |
| POST | `/api/v1/venue/claims/{claimId}/store`, `/collect` | Clerk |
| POST | `/api/v1/webhooks/clerk` | Svix signature |

The live OpenAPI spec is served at `/openapi.json` (docs at `/docs`).

Errors are `{"error": "<Name>", "message": "..."}`. Clients switch on `error`, e.g. `EventNotOpenError`, `PositionOccupiedError`, `ClaimWrongStateError`, `NotVenueAccountError`. `EventNotFoundError` also answers `GET /venue/claims` when `eventId` is unknown or belongs to another venue.

Liveness (`GET /health`) never touches the database, so a DB outage doesn't restart the container; readiness (`GET /health/ready`) checks it and answers 503 `ServiceUnavailableError` while it's down. Request bodies over 64 KiB are rejected with 413 `ContentTooLargeError`.

Both listing endpoints (`GET /venue/events`, `GET /venue/claims`) return their newest rows first by default — the per-event claims list used to be oldest first — and paginate with `page`/`pageSize` (1-based, default 20, max 100; a short page is the last one). On the claims list, `sortBy` is `createdAt` (default), `storedAt` or `collectedAt`, `sortOrder` is `desc` (default) or `asc`; nulls sort last and the id breaks ties.

## Logging

Logs go to stderr, one line per event. `LOG_FORMAT=text` (default) is for reading in a terminal;
`LOG_FORMAT=json` (set in the Docker image) writes one JSON object per line for log tools. `LOG_LEVEL` sets
the level (`DEBUG`, `INFO`, ...) for the app's and uvicorn's loggers.

Every request gets an ID: the caller's `X-Request-ID` header if it is short and plain, otherwise a new one.
It is returned in the `X-Request-ID` response header (also on 500s) and attached to every log line written
while handling that request, so one request's lines can be found together. Each request also gets one
access line (`GET /api/v1/health 200 1ms`), with guest and venue tokens masked (`c_***`).

```json
{"timestamp": "2026-11-29T14:59:25.401467+00:00", "level": "INFO", "logger": "amulock", "request_id": "3abd2175b7e149a798a5641cbfe61153", "message": "GET /api/v1/health 200 1ms"}
```

## Project Structure

```
app/
  api/v1/          routers: health, guest, venue, webhook (Clerk)
  config/          settings, database (auto-commit sessions), logging, rate limiter
  dependencies/    Clerk auth -> current venue
  middleware/      request ID + access log, request body size limit
  models/          venues, positions, events, claims (+ enums)
  schemas/         CamelModel request/response models
  services/        business logic: venue (venue, events, positions), claim (lifecycle), guest (guest app), ownership (scoping/locking helpers)
  utils/           errors, tokens, contact encryption/hashing
  tests/           pytest suite (Postgres)
alembic/           migrations
scripts/           seed (demo data), clerk_token (session token for local calls)
```

See [`AGENTS.md`](AGENTS.md) for conventions.
