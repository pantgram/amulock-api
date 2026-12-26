from app.tests.conftest import API


class TestCamelCaseResponses:
    async def test_venue_keys_are_camel_case(self, client, venue_headers):
        body = (await client.get(f"{API}/venue/me", headers=venue_headers)).json()

        assert set(body) == {"id", "name", "venueToken"}

    async def test_contract_uses_camel_case(self, client):
        spec = (await client.get("/openapi.json")).json()
        event = spec["components"]["schemas"]["EventResponse"]["properties"]

        assert "openedAt" in event
        assert "opened_at" not in event

    async def test_every_api_route_declares_a_response_model(self, client):
        spec = (await client.get("/openapi.json")).json()
        for path, methods in spec["paths"].items():
            for method, operation in methods.items():
                code, ok = next(((c, r) for c, r in operation["responses"].items() if c.startswith("2")), (None, None))
                assert ok is not None, f"{method.upper()} {path} has no success response"
                if code == "204":  # No Content has no body to model; the spec forbids documenting one.
                    assert "content" not in ok, f"{method.upper()} {path} documents a body on a 204"
                else:
                    assert ok.get("content"), f"{method.upper()} {path} has no response model"


class TestContract:
    async def test_endpoints(self, client):
        paths = set((await client.get("/openapi.json")).json()["paths"])

        assert paths == {
            "/api/v1/health",
            "/api/v1/health/ready",
            "/api/v1/guest/venues/{venue_token}",
            "/api/v1/guest/claims",
            "/api/v1/guest/claims/{guest_token}",
            "/api/v1/venue/me",
            "/api/v1/venue/me/rotate-token",
            "/api/v1/venue/events",
            "/api/v1/venue/events/current",
            "/api/v1/venue/events/{event_id}",
            "/api/v1/venue/events/{event_id}/open",
            "/api/v1/venue/events/{event_id}/close",
            "/api/v1/venue/positions",
            "/api/v1/venue/positions/{position_id}",
            "/api/v1/venue/claims",
            "/api/v1/venue/claims/search",
            "/api/v1/venue/claims/by-token/{guest_token}",
            "/api/v1/venue/claims/{claim_id}",
            "/api/v1/venue/claims/{claim_id}/store",
            "/api/v1/venue/claims/{claim_id}/move",
            "/api/v1/venue/claims/{claim_id}/collect",
            "/api/v1/webhooks/clerk",
        }


class TestDbSessionScope:
    def test_every_route_commits_before_responding(self):
        """Every get_db must be scope="function" (use DbSession): the default commits after the response."""
        from fastapi.routing import APIRoute

        from app.config.database import get_db
        from app.main import app

        def db_scopes(dependant):
            for dep in dependant.dependencies:
                if dep.call is get_db:
                    yield dep.scope
                yield from db_scopes(dep)

        def api_routes(router):
            # FastAPI keeps included routers nested (app.routes holds wrappers with .original_router).
            for route in router.routes:
                if isinstance(route, APIRoute):
                    yield route
                elif (included := getattr(route, "original_router", None)) is not None:
                    yield from api_routes(included)

        found = 0
        for route in api_routes(app.router):
            for scope in db_scopes(route.dependant):
                found += 1
                assert scope == "function", f"{route.path} injects get_db with scope={scope!r}; use DbSession"
        assert found > 20  # every Venue and Guest route, plus get_current_venue

    async def test_failed_commit_is_a_500_not_a_success(self, client, venue_headers, monkeypatch):
        from sqlalchemy.ext.asyncio import AsyncSession

        async def failing_commit(self):
            raise RuntimeError("commit failed")

        monkeypatch.setattr(AsyncSession, "commit", failing_commit)
        response = await client.post(
            f"{API}/venue/events", headers=venue_headers, json={"name": "Night", "startsAt": "2026-11-27T22:00:00Z"}
        )

        assert response.status_code == 500
        assert response.json()["error"] == "InternalServerError"


class TestErrorFormats:
    async def test_oversized_body_is_rejected_as_json(self, client):
        from app.middleware.body_size import BODY_TOO_LARGE_MESSAGE, MAX_BODY_SIZE

        response = await client.post(
            f"{API}/guest/claims",
            json={"venueId": "00000000-0000-0000-0000-000000000000", "pad": "x" * MAX_BODY_SIZE},
        )

        assert response.status_code == 413
        assert response.json() == {"error": "ContentTooLargeError", "message": BODY_TOO_LARGE_MESSAGE}

    async def test_oversized_chunked_body_is_rejected_as_json(self, client):
        from app.middleware.body_size import BODY_TOO_LARGE_MESSAGE, MAX_BODY_SIZE

        async def body():
            yield b"x" * (MAX_BODY_SIZE + 1)

        response = await client.post(f"{API}/guest/claims", content=body())

        assert response.status_code == 413
        assert response.json() == {"error": "ContentTooLargeError", "message": BODY_TOO_LARGE_MESSAGE}

    async def test_validation_error_format(self, client, venue_headers):
        response = await client.post(
            f"{API}/venue/events", headers=venue_headers, json={"name": "", "startsAt": "2026-11-27T22:00:00Z"}
        )

        assert response.status_code == 422
        body = response.json()
        assert body["error"] == "ValidationError"
        assert body["message"] == "Invalid request data"
        assert body["details"][0]["path"] == "name"

    async def test_domain_error_format(self, client, session):
        from app.tests.conftest import auth_headers_for, create_venue

        venue = await create_venue(session, event_status=None)
        response = await client.get(f"{API}/venue/events/current", headers=auth_headers_for(venue))

        assert response.status_code == 409
        assert response.json() == {"error": "EventNotOpenError", "message": "There is no open event at this venue"}

    async def test_unknown_route_returns_404(self, client):
        response = await client.get(f"{API}/does-not-exist")

        assert response.status_code == 404
        assert response.json() == {"error": "NotFoundError", "message": "Not Found"}

    async def test_unhandled_error_is_masked(self, session_factory):
        from fastapi import APIRouter
        from httpx import ASGITransport, AsyncClient

        from app.main import app

        router = APIRouter()

        @router.get("/__boom")
        async def boom():
            raise RuntimeError("secret detail")

        app.include_router(router)
        try:
            transport = ASGITransport(app=app, raise_app_exceptions=False)
            async with AsyncClient(transport=transport, base_url="http://test") as raw:
                response = await raw.get("/__boom")
        finally:
            app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != "/__boom"]

        assert response.status_code == 500
        assert response.json() == {"error": "InternalServerError", "message": "An unexpected error occurred"}
