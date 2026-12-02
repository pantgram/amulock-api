import pytest

from app.config.settings import settings


def _preflight(origin: str) -> dict:
    return {"Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}


@pytest.mark.parametrize("origin", settings.cors_origins_list)
async def test_preflight_allows_configured_origins(client, origin):
    response = await client.options("/api/v1/guest/claims", headers=_preflight(origin))

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == origin


async def test_simple_request_from_allowed_origin_gets_cors_headers(client):
    origin = settings.cors_origins_list[0]

    response = await client.get("/api/v1/health", headers={"Origin": origin})

    assert response.headers["access-control-allow-origin"] == origin
    assert "X-Request-ID" in response.headers["access-control-expose-headers"]


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example.com",
        "https://guest.example.com.evil.com",  # no prefix/suffix matching
        "guest.example.com",  # scheme matters
    ],
)
async def test_preflight_rejects_other_origins(client, origin):
    response = await client.options("/api/v1/guest/claims", headers=_preflight(origin))

    assert response.status_code == 400
    assert "access-control-allow-origin" not in response.headers
