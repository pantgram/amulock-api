# Plan: remaining fixes after the Dec 6/7 reviews

Everything here is code, tests, or docs — **no model changes, no migrations**. Units are commit-sized;
run the verification block after each.

```bash
docker compose up -d db-test
uv run ruff check . && uv run ruff format --check .
uv run pytest
```

Baseline at plan time: HEAD = `8866436` ("make clerk async"), working tree has the guest read
rate limits + `create_positions`/`update_venue` refresh removal (reviewed, correct, 115 tests green).

---

## 1. Finish the in-flight guest read rate limits (complete the working tree)

The decorators and setting exist; what's missing is test coverage (the suite is blind to this class
of bug: `disable_rate_limits` turns the limiter off **before** slowapi evaluates the limit lambda,
so a missing/renamed setting = production 500s with all tests passing) and documentation.

- `app/config/settings.py` — comment + raise the default:
  ```python
  # Per client IP on the two guest GETs (venue QR scan, claim polling). Higher than the write limit:
  # guests polling their claim screen behind one NAT (the venue's Wi-Fi) share this budget.
  guest_read_rate_limit: str = "600/minute"
  ```
  300/min ≈ 10 concurrent pollers per public IP; 600 leaves headroom. It only stops floods.
- `.env.example` — next to `GUEST_CLAIM_RATE_LIMIT`:
  ```
  # Rate limit per client IP on guest reads (venue QR scan + claim polling). Shared on venue Wi-Fi.
  GUEST_READ_RATE_LIMIT="600/minute"
  ```
- `app/tests/test_claims.py` — two tests mirroring `test_limit_comes_from_settings`
  (monkeypatch `limiter.enabled = True`, `settings.guest_read_rate_limit = "2/minute"`,
  `limiter.reset()`, 3 requests, reset again):
  - `GET /guest/venues/{venue.venue_token}` → `[200, 200, 429]`, third body
    `{"error": "RateLimitedError", ...}`
  - claim-polling: create a guest claim first (one POST against the 120/min write bucket is fine),
    then 3 × `GET /guest/claims/{guest_token}` → `[200, 200, 429]`
  Counters are keyed per endpoint function, so the two tests don't interfere; keep the reset() calls.
- Update the guest rate-limit mention in `AGENTS.md` ("Guest endpoints" / auth section): reads are
  limited too, not just `POST /guest/claims`.

Commit: "limit guest reads per IP" (working tree + the above).

## 2. Deployment safety: warn about dev defaults in production

Environments that relied on the old defaults fail *closed* (missing vars fail fast at boot; wrong
CORS/azp rejects requests) — safe, but it looks like an outage rather than a misconfiguration.

- `app/config/settings.py`:
  - Module-level constants so the defaults and the check can't drift:
    ```python
    _DEV_ORIGINS = "http://localhost:5173,http://localhost:5174"
    ```
    used as the default of both `cors_origins` and `clerk_authorized_parties`.
  - Method on `Settings`:
    ```python
    def production_setup_warnings(self) -> list[str]:
        """Warnings for production running with development-looking defaults (both fail closed)."""
        if self.node_env != "production":
            return []
        warnings = []
        if self.cors_origins == _DEV_ORIGINS:
            warnings.append("CORS_ORIGINS is the development default; the Guest and Venue apps' origins will be rejected.")
        if self.clerk_authorized_parties == _DEV_ORIGINS:
            warnings.append(
                "CLERK_AUTHORIZED_PARTIES is the development default; every Clerk token will be rejected (401)."
            )
        return warnings
    ```
    Warning, not crash: a deploy that intentionally matches the defaults must not be bricked.
- `app/main.py` `lifespan` — before the startup log:
  ```python
  for warning in settings.production_setup_warnings():
      logger.warning(warning)
  ```
- `app/tests/test_settings.py` — three unit tests (monkeypatching settings attributes works;
  computed fields recompute per access — the pattern `test_auth.py` already uses):
  - default `node_env` → no warnings
  - `node_env = "production"` with dev defaults → both messages
  - `node_env = "production"` + real origins → no warnings
- `.env.example` + `README.md` — a short **Production** checklist of vars that must be set
  explicitly: `DATABASE_URL`, `CORS_ORIGINS`, `CLERK_SECRET_KEY`, `CLERK_AUTHORIZED_PARTIES`,
  `CLERK_WEBHOOK_SECRET`, `CONTACT_SECRET_KEY`, and `FORWARDED_ALLOW_IPS` behind a proxy.

Commit: "warn when production runs on dev defaults".

## 3. Document that `positionId` implies store

The `or` semantics were kept (review decision), so the implicit store is part of the contract —
say so where the contract is defined. No behavior change.

- `app/schemas/venue.py` `ClaimCreateRequest`:
  - `store`: "Store it right away: at `positionId` if given, else the next free position."
  - `position_id`: "Choosing a position implies storing: the claim is stored there immediately
    (PositionNotFoundError / PositionOccupiedError as for store)."
- `app/api/v1/venue.py` `create_claim` docstring: add "`positionId` implies storing."

Commit: "document that positionId implies store".

## 4. Webhook: ignore non-object payloads

A valid-signature payload that isn't a JSON object currently hits `event.get` → masked 500 →
Clerk retries forever. Only Clerk can trigger it, but the guard is two lines.

- `app/api/v1/webhook.py`, after `verify_webhook`:
  ```python
  if not isinstance(event, dict):
      logger.warning("Webhook ignored: payload is not a JSON object")
      return WebhookAckResponse()
  ...
  data = event.get("data")
  if not isinstance(data, dict):
      data = {}
  ```
  (replaces `data = event.get("data") or {}`, which lets a non-dict `data` through)
- `app/tests/test_webhook.py` — generalize the `signed` helper to accept `bytes`
  (`signed_raw(b"[]")`), then: signed non-object payload → 200 `{"received": true}`, no venue
  created. Optional second case: `{"type": "user.created", "data": [1]}` → 200, ignored.

Commit: "webhook: ack non-object payloads".

## 5. Stable event list ordering

- `app/services/venue.py` `list_events`:
  ```python
  .order_by(Event.starts_at.desc(), Event.id)
  ```
- `app/tests/test_venue_flow.py` — two events with the same `startsAt`; two consecutive
  `GET /venue/events` calls return the same order (asserts determinism without depending on
  UUID ordering semantics).

Commit: "tiebreak event list order by id".

## 6. Docs + CI

- `README.md`:
  - Project Structure: `services/` now lists venue (venue, events, positions), claim (lifecycle),
    guest (guest app), ownership (scoping/locking helpers).
  - Cross-cutting/features: guest writes 120/min, reads 600/min per client IP.
- `scripts/clerk_token.py` docstring — one sentence: `.env.example` sets
  `CLERK_AUTHORIZED_PARTIES` to the dev Venue origin; set it to `""` in your local `.env` to use
  script-minted tokens (they carry no `azp`).
- `.github/workflows/ci.yml` (remote: `github.com/pantgram/amulock-api`):
  ```yaml
  name: CI
  on:
    push: { branches: [main] }
    pull_request:
  jobs:
    test:
      runs-on: ubuntu-latest
      services:
        postgres:
          image: docker.io/library/postgres:16
          env: { POSTGRES_USER: amulock, POSTGRES_PASSWORD: amulock, POSTGRES_DB: amulock_test }
          ports: ["5433:5432"]
          options: >-
            --health-cmd "pg_isready -U amulock -d amulock_test"
            --health-interval 2s --health-timeout 5s --health-retries 15
      steps:
        - uses: actions/checkout@v4
        - uses: astral-sh/setup-uv@v5
          with: { enable-cache: true }
        - run: uv sync --frozen
        - run: uv run ruff check .
        - run: uv run ruff format --check .
        - run: uv run pytest
          env:
            TEST_DATABASE_URL: postgresql+asyncpg://amulock:amulock@localhost:5433/amulock_test
  ```
  The other env stubs come from `conftest.py` (`os.environ.setdefault`); the DB name ends in
  `_test` as the guard requires.
- `AGENTS.md` — replace "There is no CI yet…" with: CI runs ruff + pytest on a Postgres service;
  still run both locally before pushing.

Commit: "docs refresh + CI workflow".

---

## Verification (final)

1. The per-unit block above.
2. Optional belt-and-braces (no model changes, so this is confirmation only):
   `alembic upgrade head` → `alembic check` → `downgrade base` → `upgrade head` on a scratch DB.

## Explicitly deferred

- Strict `store`/`positionId` validation (contract decision; documented-only for now).
- DB-readiness health check (liveness-only until Kubernetes).
- Pending-claim cleanup job, staff roles, notifications, contact retention (AGENTS.md backlog).

## Open decision

`guest_read_rate_limit` value: plan assumes **600/minute** (venue Wi-Fi NAT headroom for polling).
Alternative: keep 300/minute if the guest app is known to back off on 429 or poll on cellular.
