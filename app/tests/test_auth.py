from datetime import datetime, timezone

import jwt as pyjwt
import pytest

from app.config.settings import settings
from app.tests.conftest import API, make_test_token


class TestVenueAuth:
    async def test_venue_me_with_valid_token(self, client, venue, venue_headers):
        response = await client.get(f"{API}/venue/me", headers=venue_headers)

        assert response.status_code == 200
        body = response.json()
        assert body["id"] == str(venue.id)
        assert body["name"] == "Demo Club"

    async def test_missing_token_is_401(self, client):
        response = await client.get(f"{API}/venue/me")

        assert response.status_code == 401
        assert response.json() == {"error": "UnauthorizedError", "message": "Unauthorized"}

    async def test_expired_token_is_401(self, client, venue):
        token = make_test_token(venue.clerk_id, expires_in=-30)
        response = await client.get(f"{API}/venue/me", headers={"Authorization": f"Bearer {token}"})

        assert response.status_code == 401

    async def test_clerk_account_without_venue_is_403(self, client):
        token = make_test_token("user_stranger")
        response = await client.get(f"{API}/venue/me", headers={"Authorization": f"Bearer {token}"})

        assert response.status_code == 403
        assert response.json()["error"] == "NotVenueAccountError"

    async def test_venues_only_see_themselves(self, client, session, venue_headers):
        from app.tests.conftest import auth_headers_for, create_venue

        other = await create_venue(session, name="Other Club")
        mine = (await client.get(f"{API}/venue/me", headers=venue_headers)).json()
        theirs = (await client.get(f"{API}/venue/me", headers=auth_headers_for(other))).json()

        assert mine["name"] == "Demo Club"
        assert theirs["name"] == "Other Club"


class TestVenueProfile:
    async def test_rename(self, client, venue_headers):
        response = await client.patch(f"{API}/venue/me", headers=venue_headers, json={"name": "  Club Nox  "})

        assert response.status_code == 200
        assert response.json()["name"] == "Club Nox"
        assert (await client.get(f"{API}/venue/me", headers=venue_headers)).json()["name"] == "Club Nox"

    async def test_guests_see_the_new_name(self, client, venue, venue_headers):
        await client.patch(f"{API}/venue/me", headers=venue_headers, json={"name": "Club Nox"})

        venue_page = await client.get(f"{API}/guest/venues/{venue.venue_token}")
        assert venue_page.json()["venueName"] == "Club Nox"

    @pytest.mark.parametrize("name", ["", "   ", "x" * 121])
    async def test_invalid_name(self, client, venue_headers, name):
        response = await client.patch(f"{API}/venue/me", headers=venue_headers, json={"name": name})

        assert response.status_code == 422
        assert response.json()["error"] == "ValidationError"

    async def test_requires_venue_login(self, client):
        response = await client.patch(f"{API}/venue/me", json={"name": "Club Nox"})

        assert response.status_code == 401


class TestVenueTokenRotation:
    async def test_a_new_token_is_returned(self, client, venue, venue_headers):
        old_token = venue.venue_token

        response = await client.post(f"{API}/venue/me/rotate-token", headers=venue_headers)

        assert response.status_code == 200
        assert response.json()["venueToken"] != old_token
        mine = await client.get(f"{API}/venue/me", headers=venue_headers)
        assert mine.json()["venueToken"] == response.json()["venueToken"]

    async def test_the_old_qr_dies_and_the_new_one_works(self, client, venue, venue_headers):
        old_token = venue.venue_token
        new_token = (await client.post(f"{API}/venue/me/rotate-token", headers=venue_headers)).json()["venueToken"]

        dead = await client.get(f"{API}/guest/venues/{old_token}")
        assert dead.status_code == 404
        assert dead.json() == {"error": "VenueNotFoundError", "message": "Unknown venue QR"}

        alive = await client.get(f"{API}/guest/venues/{new_token}")
        assert alive.status_code == 200
        assert alive.json()["venueName"] == venue.name

    async def test_claims_opened_before_the_rotation_keep_their_guest_token(self, client, venue, venue_headers):
        page = await client.get(f"{API}/guest/venues/{venue.venue_token}")
        assert page.status_code == 200
        claim = (
            await client.post(
                f"{API}/guest/claims",
                json={"venueId": str(venue.id), "contactType": "email", "contact": "guest@example.com"},
            )
        ).json()

        await client.post(f"{API}/venue/me/rotate-token", headers=venue_headers)

        polled = await client.get(f"{API}/guest/claims/{claim['guestToken']}")
        assert polled.status_code == 200
        assert polled.json()["guestToken"] == claim["guestToken"]

    async def test_requires_venue_login(self, client):
        response = await client.post(f"{API}/venue/me/rotate-token")

        assert response.status_code == 401


def _rs256(signing_key, sub, azp="http://localhost:5174", expires_in=3600) -> str:
    """A Clerk-shaped session token, signed the way Clerk signs real ones."""
    now = int(datetime.now(timezone.utc).timestamp())
    claims = {"sub": sub, "azp": azp, "iat": now, "nbf": now, "exp": now + expires_in}
    return pyjwt.encode(claims, signing_key, algorithm="RS256")


class TestRealClerkVerification:
    """The real authenticate_clerk_request and the real Clerk SDK, offline."""

    @pytest.fixture
    def clerk(self, monkeypatch, mock_clerk_auth):
        """Undo the SDK double and configure a PEM key generated here. Returns the venue's key and a forger's."""
        from clerk_backend_api.security import authenticate_request_async, verifytoken
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        monkeypatch.setattr("app.dependencies.auth.authenticate_request_async", authenticate_request_async)

        # A PEM key keeps the SDK offline. Both fetches are closed too: the async SDK path only ever calls
        # _fetch_jwks_async, so this makes sure the suite can never reach Clerk.
        monkeypatch.setattr(verifytoken, "_fetch_jwks", lambda options: pytest.fail("the test tried to fetch JWKS"))

        async def no_fetch_async(options):
            pytest.fail("the test tried to fetch JWKS")

        monkeypatch.setattr(verifytoken, "_fetch_jwks_async", no_fetch_async)

        def generate():
            return rsa.generate_private_key(public_exponent=65537, key_size=2048)

        key, forger = generate(), generate()
        public_pem = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        # One line, as the Clerk dashboard copies it.
        monkeypatch.setattr(settings, "clerk_jwt_key", "".join(public_pem.decode().splitlines()))
        return key, forger

    async def test_a_token_signed_by_clerk_is_accepted(self, client, venue, clerk):
        key, _ = clerk
        headers = {"Authorization": f"Bearer {_rs256(key, venue.clerk_id)}"}

        response = await client.get(f"{API}/venue/me", headers=headers)

        assert response.status_code == 200 and response.json()["id"] == str(venue.id)

    async def test_a_forged_signature_is_401(self, client, venue, clerk):
        _, forger = clerk
        headers = {"Authorization": f"Bearer {_rs256(forger, venue.clerk_id)}"}

        response = await client.get(f"{API}/venue/me", headers=headers)

        assert response.status_code == 401 and response.json()["error"] == "UnauthorizedError"

    async def test_an_origin_outside_the_allowlist_is_401(self, client, venue, clerk, monkeypatch):
        key, _ = clerk
        monkeypatch.setattr(settings, "clerk_authorized_parties", "https://venue.example.com")
        token = _rs256(key, venue.clerk_id, azp="https://evil.example")

        response = await client.get(f"{API}/venue/me", headers={"Authorization": f"Bearer {token}"})

        assert response.status_code == 401 and response.json()["error"] == "UnauthorizedError"

    async def test_an_empty_allowlist_skips_the_azp_check(self, client, venue, clerk, monkeypatch):
        """Why production warns about an empty CLERK_AUTHORIZED_PARTIES: the SDK then accepts any origin."""
        key, _ = clerk
        monkeypatch.setattr(settings, "clerk_authorized_parties", "")
        token = _rs256(key, venue.clerk_id, azp="https://evil.example")

        response = await client.get(f"{API}/venue/me", headers={"Authorization": f"Bearer {token}"})

        assert response.status_code == 200
