import urllib.parse
from typing import Literal

from pydantic import computed_field, field_validator
from pydantic_settings import BaseSettings
from svix.webhooks import Webhook

# The development default of CORS_ORIGINS and CLERK_AUTHORIZED_PARTIES (the local Guest + Venue apps).
_DEV_ORIGINS = "http://localhost:5173,http://localhost:5174"


class Settings(BaseSettings):
    database_url: str
    # Seconds before asyncpg cancels a command on a pooled connection; 0 disables it. A stuck query
    # then fails its request (a masked 500 with the request ID) instead of pinning a worker on it.
    # Alembic's env.py builds its own engine without it, so long DDL in migrations is never killed.
    db_command_timeout: int = 15
    # Path to a PEM CA bundle for verified TLS to Postgres (certificate chain + hostname, i.e.
    # verify-full). Empty → whatever DATABASE_URL asks for: sslmode=require stays encrypted but
    # unverified, which production warns about.
    database_ssl_root_cert: str = ""
    node_env: str = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # Logs go to stderr: "text" is readable (local), "json" is one object per line (production).
    log_format: Literal["json", "text"] = "text"

    # Comma-separated browser origins allowed by CORS (Guest app, Venue app), scheme included.
    cors_origins: str = _DEV_ORIGINS

    clerk_secret_key: str
    # PEM public key: networkless verification. Empty → JWKS fallback.
    clerk_jwt_key: str
    # Comma-separated `azp` allowlist; parsed into clerk_authorized_parties_list. Empty skips the check
    # (tokens from any origin), which production warns about.
    clerk_authorized_parties: str = _DEV_ORIGINS
    # Svix signing secret of the Clerk webhook endpoint (whsec_...). Empty → every delivery is rejected.
    # Anything else must be usable by Svix, or the boot stops.
    clerk_webhook_secret: str

    # Secret for guest contacts: the encryption and lookup-hash keys are derived from it.
    # Changing it makes existing contacts unreadable and unsearchable.
    contact_secret_key: str

    # Per client IP on POST /guest/claims (slowapi syntax). Guests on the venue's Wi-Fi or a carrier
    # network share one public IP, so keep it high enough for a busy door; it only stops floods.
    # Behind a reverse proxy, set FORWARDED_ALLOW_IPS (read by uvicorn) so the real client IP is used.
    guest_claim_rate_limit: str = "120/minute"
    # Per client IP on the two guest GETs (venue QR scan, claim polling). Higher than the write limit:
    # guests polling their claim screen behind one NAT (the venue's Wi-Fi) share this budget.
    guest_read_rate_limit: str = "600/minute"
    # Per client IP across all Venue endpoints. Generous: a venue's counter devices share one public
    # IP, and a device polling the claims list every second is legitimate traffic. Behind a reverse
    # proxy, set FORWARDED_ALLOW_IPS (read by uvicorn) so the real client IP is used.
    venue_rate_limit: str = "600/minute"

    @field_validator("clerk_webhook_secret")
    @classmethod
    def _usable_webhook_secret(cls, value: str) -> str:
        """A secret Svix can't parse never works, so refuse it at boot instead of on every delivery: as a
        'bad signature' 400 (binascii.Error, a ValueError), or for 'whsec_' as a masked 500
        (EmptyWebhookSecretError, which the router doesn't catch)."""
        if value:
            try:
                Webhook(value)
            except Exception as exc:
                raise ValueError("CLERK_WEBHOOK_SECRET must be the endpoint's signing secret (whsec_...)") from exc
        return value

    @computed_field
    @property
    def clerk_authorized_parties_list(self) -> list[str]:
        # Never pass the raw comma-separated string to AuthenticateRequestOptions:
        # it would become a single allowlist element and every request would fail.
        return [party.strip() for party in self.clerk_authorized_parties.split(",") if party.strip()]

    @computed_field
    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @computed_field
    @property
    def async_database_url(self) -> str:
        """DATABASE_URL for SQLAlchemy + asyncpg, whatever form the provider gives it in.

        - Scheme: postgres://, postgresql:// or postgresql+<driver>:// becomes postgresql+asyncpg://
          (otherwise SQLAlchemy loads psycopg, which isn't installed).
        - libpq's sslmode becomes asyncpg's ssl (same values), so sslmode=require still enforces TLS;
          other libpq-only params (sslrootcert, sslcert, sslkey, channel_binding) are dropped:
          SQLAlchemy would pass them to asyncpg as kwargs it rejects, and a custom CA can only reach
          asyncpg as an SSLContext in connect_args anyway — that's what DATABASE_SSL_ROOT_CERT
          builds (app/config/database.py).
        - With DATABASE_SSL_ROOT_CERT set, sslmode is dropped too, so the verified SSLContext has
          unambiguous precedence over the URL (SQLAlchemy lets connect_args override the query).
        """
        parsed = urllib.parse.urlparse(self.database_url)
        if parsed.scheme == "postgres" or parsed.scheme.split("+")[0] == "postgresql":
            parsed = parsed._replace(scheme="postgresql+asyncpg")
        query = urllib.parse.parse_qs(parsed.query)
        sslmode = query.pop("sslmode", None)
        unsupported = {"channel_binding", "sslrootcert", "sslcert", "sslkey"}
        if self.database_ssl_root_cert:
            sslmode = None
        filtered = {k: v for k, v in query.items() if k not in unsupported}
        if sslmode and "ssl" not in filtered:
            filtered["ssl"] = sslmode
        return urllib.parse.urlunparse(parsed._replace(query=urllib.parse.urlencode(filtered, doseq=True)))

    def production_setup_warnings(self) -> list[str]:
        """Warnings for production running with development-looking defaults. The defaults fail closed; an
        empty CLERK_AUTHORIZED_PARTIES, an empty CLERK_WEBHOOK_SECRET and a weak CONTACT_SECRET_KEY would be
        used silently, so a warning is all that flags them."""
        if self.node_env != "production":
            return []
        warnings = []
        if self.cors_origins == _DEV_ORIGINS:
            warnings.append(
                "CORS_ORIGINS is the development default; the Guest and Venue apps' origins will be rejected."
            )
        if not self.clerk_authorized_parties_list:
            warnings.append(
                "CLERK_AUTHORIZED_PARTIES is empty; Clerk session tokens are accepted from any origin (no azp check)."
            )
        elif self.clerk_authorized_parties == _DEV_ORIGINS:
            warnings.append(
                "CLERK_AUTHORIZED_PARTIES is the development default; every Clerk token will be rejected (401)."
            )
        if not self.clerk_webhook_secret:
            warnings.append(
                "CLERK_WEBHOOK_SECRET is empty; every Clerk webhook delivery is rejected, so no venue account "
                "can be provisioned or removed."
            )
        if len(self.contact_secret_key) < 32:
            warnings.append(
                "CONTACT_SECRET_KEY is shorter than 32 characters; guest contacts would be encrypted and "
                'hashed under a guessable key. Generate one with: python -c "import secrets; '
                'print(secrets.token_urlsafe(32))"'
            )
        # Parsed, not substring-searched: sslmode=verify-full (verified on its own) must not match.
        sslmode = urllib.parse.parse_qs(urllib.parse.urlparse(self.database_url).query).get("sslmode", [])
        if "require" in sslmode and not self.database_ssl_root_cert:
            warnings.append(
                "DATABASE_URL uses sslmode=require: the connection is encrypted but the server "
                "certificate is not verified; use verify-full and set DATABASE_SSL_ROOT_CERT to the "
                "CA bundle."
            )
        return warnings

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


settings = Settings()
