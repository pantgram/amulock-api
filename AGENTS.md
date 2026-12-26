# AGENTS.md — Amulock API

FastAPI + SQLAlchemy 2.0 (async) + PostgreSQL REST API for Amulock, the digital cloakroom. Package manager is **uv** (always `uv run ...`, never plain `python`/`pytest`). Same layout and conventions as `homidirect-api` (`develop`).

This is the only instruction file (`CLAUDE.md` is gitignored): update this file, don't create one.

## Commands

```bash
uv sync                                              # install deps (dev group included)
docker compose up -d db-test                         # test Postgres on :5433 (tmpfs, throwaway)
uv run pytest                                        # full suite (Postgres, ~10s)
uv run pytest app/tests/test_auth.py -k name         # focused test
uv run ruff check . && uv run ruff format .          # lint (line length 120; rules E,F,I,N,W) — baseline is clean
uv run uvicorn app.main:app --reload --port 5000     # dev server (docs at /docs)
uv run alembic upgrade head                          # apply migrations
uv run alembic revision --autogenerate -m "..."      # generate migration
uv run python -m scripts.seed --clerk-user-id user_x # positions and an open event for the webhook-created venue
uv run python -m scripts.clerk_token --clerk-user-id user_x  # mint a Clerk session token (dev instance; needs empty CLERK_AUTHORIZED_PARTIES)
```

CI (`.github/workflows/ci.yml`) runs ruff, the Alembic chain and pytest on a Postgres service; still run them locally before pushing.

## Environment gotchas

- `app/config/settings.py` loads `.env` from the **current working directory**. Environment variables take priority over the file.
- Required settings with no default: `DATABASE_URL`, `CLERK_SECRET_KEY`, `CLERK_JWT_KEY`, `CLERK_WEBHOOK_SECRET`, `CONTACT_SECRET_KEY`. `CLERK_JWT_KEY` and `CLERK_WEBHOOK_SECRET` may be empty: an empty JWT key falls back to JWKS, an empty webhook secret rejects every delivery (and is warned about in production); any other value must be a usable `whsec_…` or the boot stops. Alembic and the app import `settings` at module load, so anything touching `app.*` fails without them.
- Logs go to stderr. `LOG_FORMAT` is `text` (default) or `json` (set in the Dockerfile); `LOG_LEVEL` is uppercase (`INFO`, ...). An invalid value fails at startup.
- `settings.async_database_url` prepares `DATABASE_URL` for SQLAlchemy + asyncpg: scheme rewritten to `postgresql+asyncpg`, `sslmode` mapped to asyncpg's `ssl` (so `sslmode=require` still enforces TLS) and libpq-only params asyncpg rejects (`sslrootcert`, `sslcert`, `sslkey`, `channel_binding`) dropped — a custom CA can only reach asyncpg as an `SSLContext` in `connect_args`, never as a URL param. With `DATABASE_SSL_ROOT_CERT` set, the `sslmode` mapping is dropped too, so the context has unambiguous precedence (SQLAlchemy merges `connect_args` over the URL query). Use it, not `database_url`, for engines.
- `DB_COMMAND_TIMEOUT` (seconds, default 15, `0` = off) becomes asyncpg's `command_timeout` through `build_connect_args` in `app/config/database.py`: a stuck query is cancelled and surfaces as a masked 500 with the request ID instead of pinning a worker. `0` must be omitted, not passed: asyncpg treats `command_timeout <= 0` as an immediate timeout (its own off is the default). Alembic's `env.py` builds its own engine without connect_args, so long DDL in migrations is never killed.
- `DATABASE_SSL_ROOT_CERT` (path to a PEM CA bundle, default empty) becomes an `ssl.create_default_context(cafile=...)` — `CERT_REQUIRED` + `check_hostname`, i.e. verify-full; the context trusts the bundle, not the system store alongside it — passed as `ssl` in `build_connect_args`. Empty → the URL decides (the `sslmode` mapping above). A wrong path fails at import, i.e. at boot.
- Production warnings: with `NODE_ENV=production` the lifespan logs `settings.production_setup_warnings()`. Each warning sits next to the default it checks (through `_DEV_ORIGINS`, or an emptiness test), and `test_settings.py` reads the defaults from `Settings.model_fields`, so a default and its warning can't drift apart. Add a warning whenever you add a setting that is unsafe to leave at its default. The one warning not tied to a default: `sslmode=require` in `DATABASE_URL` without `DATABASE_SSL_ROOT_CERT` (encrypted but unverified).

## Scope for now

In: Guest endpoints (no auth: venue QR, own claim) and Venue endpoints (Clerk: events, positions, claims). Out until later: staff users/roles, an Admin app, plans/billing, notifications (SMS/email) and contact retention jobs.

## Architecture

- Layering: `app/api/v1/` (routers) → `app/services/` (business logic, one module per domain) → `app/models/` (SQLAlchemy) and `app/schemas/` (Pydantic).
- Adding a domain requires touching: new router in `app/api/v1/`, registration in `app/api/v1/__init__.py` (everything mounts under `/api/v1`), tag in `openapi_tags` in `app/main.py`, and model import in `app/models/__init__.py` (needed for Alembic autogenerate and test `create_all`).
- Sessions auto-commit: `get_db` in `app/config/database.py` commits at request end and rolls back on exception. Services/routers never call `db.commit()`. Inject it as `db: DbSession` (and the venue as `venue: CurrentVenue`), never bare `Depends(get_db)`: `DbSession` is `scope="function"`, so the commit lands before the response is sent (FastAPI's default runs it after). Guarded by `TestDbSessionScope`.
- Errors: raise `AppError` subclasses from `app/utils/errors.py`. Handlers emit `{"error", "message"}` where `error` is the class name; unhandled exceptions are masked as a generic 500 (logged). Domain errors (`ClaimNotFoundError`, `PositionOccupiedError`, `EventNotOpenError`, ...) exist so the Guest and Venue apps can switch on `error`. Add a new subclass rather than reusing a generic one when a client needs to tell the cases apart; a plain status without a subclass gets its `error` name from `error_response` in the same module, which middleware outside the handlers uses too so every answer is the same JSON.
- Request bodies over 64 KiB are rejected by `BodySizeLimitMiddleware` (413 `ContentTooLargeError`). It is registered first so it runs innermost, and its 413 still passes through CORS and the access log; FastAPI's own `max_body_size` can't be used because Starlette's body limiter replaces the response with plain text, bypassing the handlers.
- Health: `GET /health` (liveness) never touches the database, so a DB outage doesn't restart the container; `GET /health/ready` (readiness) runs `select(1)` and answers 503 `ServiceUnavailableError` when it's down.
- Logging (`app/config/logging_config.py` + `request_id_and_access_log` in `app/middleware/request_id.py`, registered in `app/main.py`): each request gets an ID (a safe incoming `X-Request-ID`, else a new one), held in `request_id_var`, added to every log line by `RequestIdFilter`, and returned in the `X-Request-ID` header. The middleware logs one line per request with `v_`/`c_` tokens masked; uvicorn's access log is disabled because it prints raw tokens. Unhandled errors are logged once, by uvicorn (with the request ID). Use `logger` from `logging_config`; never log contacts, tokens or request bodies.
- Enums are lowercase strings (`open`, `stored`) defined once in `app/models/enums.py` (`create_type=False`); mirror them as `Literal[...]` in `app/schemas/common.py`.
- IDs are UUIDs (`uuid_pk()` in `app/models/base.py`: generated in Python, `gen_random_uuid()` as the DB default). Tokens (`v_...` venue, `c_...` guest claim) are random, never primary keys.
- Guest contacts are normalized (`app/utils/contact.py`), stored Fernet-encrypted plus an HMAC-SHA256 lookup hash, both keyed from `CONTACT_SECRET_KEY`. Responses only ever carry a masked `contactHint`; search goes through `POST /venue/claims/search` so contacts stay out of URLs and logs.
- Claim lifecycle (`app/services/claim.py`): `pending → stored → collected`; closing an event turns `stored` into `unclaimed` (still collectable) and deletes `pending`. A closed event can be reopened only while it holds no claims (collected ones count too), so `unclaimed` claims only ever exist in closed events. There is no cancel: pending claims left behind will be deleted by a background task (not built yet).
- Deleting an event (`delete_event` in `app/services/venue.py`) removes a draft or a closed event that holds no claims (204). An open event must be closed first and a closed one with claims is kept, whatever the claims' status, because they hold guest contacts: both are an `EventWrongStateError`. Never cascade the delete to claims.
- Event locking (`app/services/venue.py`): `update_event`, `open_event`, `close_event` and `delete_event` all lock the event `FOR UPDATE`, so a request that waited for the lock re-reads the row (it sees the new status, or gets a 404 if the event was deleted, instead of an UPDATE that matches no row); `open_event` and `delete_event` count the event's claims once they hold the lock, so the count is stable. Creating or storing a claim locks it `FOR SHARE` first (`find_open_event(lock=True)`, `_lock_event_of_claim`). Always lock the event before its claims, or it deadlocks with `close_event`. Races are tested on two real sessions in `test_concurrency.py`.

### camelCase contract

- Every schema extends `CamelModel` (`app/schemas/base.py` — snake_case attributes, camelCase aliases, `populate_by_name=True`).
- Every route must declare `response_model` (guarded by `app/tests/test_response_conventions.py`), except a bodyless 204 (the delete), which must document no content.
- Return ORM rows directly where the schema matches; Pydantic serializes them (`from_attributes=True`).
- Eagerly load (`joinedload`/`selectinload`) any relationship a schema touches to avoid `MissingGreenlet`.

### Lists and pagination

- List endpoints paginate with `page`/`pageSize` Query params (1-based, default 20, max 100); the router computes `offset = (page - 1) * page_size` and the service takes `offset`/`page_size`. The response is a bare `list[...]` — a short page is the last one.
- Newest first, with the id as tiebreak; a dynamic `sortBy` is picked from a map like `_SORT_COLUMNS` in `app/services/claim.py` (never a raw string) and nullable columns order with `.nulls_last()`. `GET /venue/events` and `GET /venue/claims` are the templates.

### Auth (Clerk)

- Session tokens verified by `authenticate_clerk_request` in `app/dependencies/auth.py` — a thin wrapper around the `clerk-backend-api` SDK's `authenticate_request_async`, awaited, so a JWKS fetch can't block the event loop (`accepts_token=["session_token"]`, `azp` allowlist via `CLERK_AUTHORIZED_PARTIES` (defaults to the local origins; empty skips the check), optional networkless verification via `CLERK_JWT_KEY`).
- One Clerk account per venue (`venues.clerk_id`), shared on its counter devices. `get_current_venue` maps the token's `sub` to the venue; an unlinked account is a 403 `NotVenueAccountError`.
- Venue accounts are provisioned by the Clerk webhook (`POST /webhooks/clerk`, `app/api/v1/webhook.py`, Svix-signed with `CLERK_WEBHOOK_SECRET`; empty secret rejects everything): `user.created` creates an empty venue with the placeholder name `NEW_VENUE_NAME` (`"New venue"`; the venue sets its real name through the Venue endpoints; the webhook never touches names), `user.deleted` removes it only if it holds no events (a venue gets there by deleting its drafts and its empty closed events). Handlers are idempotent; tests sign real deliveries with `svix.Webhook.sign`.
- Every Venue query filters by the current venue's id (claims through `events.venue_id`). One venue never sees another's data.
- Ownership checks are plain functions in `app/services/ownership.py` (`verify_event_ownership`, `verify_position_ownership`, `verify_claim_ownership`, as in homidirect-api), called at the start of the services, never injected. Each returns the venue's row or raises its `NotFoundError` (a 404 for another venue's row too); `for_update=True` locks it (event before its claims). Lookups by something other than the id (claim by guest token, the open event) filter on `venue_id` in the service.
- Guests have no accounts: the venue token opens the venue page, the claim is created with the `venueId` from that scan, and holding the guest token is the authorization for that claim. All client-facing endpoints (guest + venue) are rate limited per client IP (slowapi, disabled in tests by an autouse fixture): guest writes via `GUEST_CLAIM_RATE_LIMIT` (`POST /guest/claims`), the two guest GETs (venue QR scan, claim polling) via `GUEST_READ_RATE_LIMIT`, and the Venue endpoints via `VENUE_RATE_LIMIT` (default 600/minute). Storage is in-memory per worker, so budgets are NOT shared across multiple uvicorn workers (fine for one worker now; needs Redis storage if scaled out). Behind a proxy, uvicorn needs `FORWARDED_ALLOW_IPS` or every client shares the proxy's IP. The Clerk webhook and health endpoints are exempt by design: the webhook's Svix signature check is fail-closed (a 429 would make Clerk retry provisioning deliveries), and orchestrators read a 429 on health as the service being down.

### Domain rules the database enforces

- One `open` event per venue (`events_one_open_per_venue`); drafts are unlimited.
- One `stored` claim per position per event (`claims_one_per_position`); a `stored` claim always has a position (`claims_check`).
- Position `(venue_id, zone, number)` is unique and `number > 0`.

## Testing (`app/tests/`)

- `conftest.py` injects fake env vars **before** importing the app, using `os.environ.setdefault` — real exported env vars leak into tests.
- `test_database.py` exercises the app engine's asyncpg connect_args on its own throwaway engine (command timeout: `pg_sleep(3)` under a 1s timeout must fail within ~1.5s); the suite's own engines get no timeout, so the timing assertion can't make other tests flaky.
- Tests run on Postgres: the `db-test` service in `docker-compose.yml` (`docker compose up -d db-test`), or any database set in `TEST_DATABASE_URL` (default `postgresql+asyncpg://amulock:amulock@localhost:5433/amulock_test`). The database name must end in `_test`: the schema is rebuilt once per session (`create_all`, not Alembic) and every table is truncated after each test. If the database is unreachable, pytest exits at once with a hint.
- Never run two `pytest` sessions against one database: they rebuild and truncate the same tables and block each other (seen on 2026-12-18: two runs deadlocked on `TRUNCATE … CASCADE`). To run a second one, use another `TEST_DATABASE_URL`, named `*_test`.
- The `amulock` logger doesn't propagate to the root logger, so `caplog` can't see its records; attach a handler to it instead (see the `log_lines` fixture in `test_logging.py`).
- The SDK's `authenticate_request_async` call is replaced with a double that accepts HS256 test tokens (`sub="user_<hex>"`), so the app's `authenticate_clerk_request` wrapper runs for real in every test. Use `make_test_token`, `create_venue`, `auth_headers_for`, and the `venue`/`venue_headers` fixtures. `TestRealClerkVerification` in `test_auth.py` covers the real SDK, offline (PEM key generated in the test).

## Alembic

- Migrations live in `alembic/versions/`. `0001` is the baseline (re-created on 2026-11-25 for the UUID schema; databases from before that must be dropped and re-created). Enum types are created by the first `op.create_table` that uses them and dropped explicitly at the end of `downgrade`.
- Postgres can't drop an enum value: rebuild the type the way `0003_drop_cancelled_claim_status.py` does (drop the dependent index/constraints, rename the type, create the new one, cast, drop the old, re-create them). Long `op.execute` lines are fine — `alembic/versions/*` is exempt from E501.
- Check a new migration with `upgrade head`, `downgrade base`, `upgrade head`, `alembic check` against a real Postgres.
