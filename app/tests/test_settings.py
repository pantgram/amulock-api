import base64

import pydantic
import pytest

from app.config.settings import Settings, settings

# What the documented generator prints: python -c "import secrets; print(secrets.token_urlsafe(32))".
STRONG_CONTACT_SECRET = "elcciE4uc9OJPVhC9OFOW_KoVKBZfrNSE1A6zWucg1c"
VALID_WEBHOOK_SECRET = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
CORS_DEFAULT_WARNING = "CORS_ORIGINS is the development default; the Guest and Venue apps' origins will be rejected."
PARTIES_DEFAULT_WARNING = (
    "CLERK_AUTHORIZED_PARTIES is the development default; every Clerk token will be rejected (401)."
)
PARTIES_EMPTY_WARNING = (
    "CLERK_AUTHORIZED_PARTIES is empty; Clerk session tokens are accepted from any origin (no azp check)."
)
WEBHOOK_EMPTY_WARNING = (
    "CLERK_WEBHOOK_SECRET is empty; every Clerk webhook delivery is rejected, so no venue account can be "
    "provisioned or removed."
)
WEAK_CONTACT_SECRET_WARNING = (
    "CONTACT_SECRET_KEY is shorter than 32 characters; guest contacts would be encrypted and hashed "
    'under a guessable key. Generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"'
)
SSLMODE_REQUIRE_WARNING = (
    "DATABASE_URL uses sslmode=require: the connection is encrypted but the server certificate is "
    "not verified; use verify-full and set DATABASE_SSL_ROOT_CERT to the CA bundle."
)
# The shape providers hand out (Neon, RDS, ...): TLS requested, not verified.
REQUIRE_URL = "postgresql://u:p@ep-x.eu-central-1.aws.neon.tech/app?sslmode=require"


def _default(field: str) -> str:
    """A field's real default, so the tests check the defaults rather than values copied into the test
    (the azp warning used to compare against a default that nothing set)."""
    return Settings.model_fields[field].default


def _production(monkeypatch, **overrides) -> None:
    """Production with everything set properly; override what a test is about."""
    monkeypatch.setattr(settings, "node_env", "production")
    monkeypatch.setattr(settings, "cors_origins", "https://guest.amulock.example,https://venue.amulock.example")
    monkeypatch.setattr(settings, "clerk_authorized_parties", "https://venue.amulock.example")
    # The module's settings has it empty in tests; without this every "no warnings" test would warn.
    monkeypatch.setattr(settings, "clerk_webhook_secret", VALID_WEBHOOK_SECRET)
    monkeypatch.setattr(settings, "contact_secret_key", STRONG_CONTACT_SECRET)
    for field, value in overrides.items():
        monkeypatch.setattr(settings, field, value)


def _async_url(database_url: str, **kwargs) -> str:
    parsed = Settings(database_url=database_url, clerk_secret_key="sk", contact_secret_key="k", **kwargs)
    return parsed.async_database_url


@pytest.mark.parametrize(
    "database_url",
    [
        "postgres://u:p@db.example.com:5432/app",
        "postgresql://u:p@db.example.com:5432/app",
        "postgresql+psycopg://u:p@db.example.com:5432/app",
        "postgresql+asyncpg://u:p@db.example.com:5432/app",
    ],
)
def test_scheme_becomes_asyncpg(database_url):
    assert _async_url(database_url) == "postgresql+asyncpg://u:p@db.example.com:5432/app"


def test_sslmode_becomes_asyncpg_ssl_and_libpq_params_are_dropped():
    """Without DATABASE_SSL_ROOT_CERT (the default): sslmode=require still enforces TLS, and the
    params SQLAlchemy would pass as kwargs asyncpg rejects are dropped."""
    url = _async_url("postgresql://u:p@db.example.com/app?sslmode=require&channel_binding=require&application_name=x")

    assert url == "postgresql+asyncpg://u:p@db.example.com/app?application_name=x&ssl=require"


def test_a_root_cert_suppresses_the_sslmode_mapping():
    """With DATABASE_SSL_ROOT_CERT set, the URL never gains an ssl param: the verified SSLContext in
    connect_args is the only TLS source (SQLAlchemy lets connect_args override the URL query)."""
    url = _async_url(REQUIRE_URL, database_ssl_root_cert="/certs/ca.pem")

    assert url == "postgresql+asyncpg://u:p@ep-x.eu-central-1.aws.neon.tech/app"


def test_explicit_ssl_wins_over_sslmode():
    url = _async_url("postgresql://u:p@db.example.com/app?ssl=verify-full&sslmode=require")

    assert url == "postgresql+asyncpg://u:p@db.example.com/app?ssl=verify-full"


def test_the_url_works_with_sqlalchemy_and_asyncpg():
    from sqlalchemy.dialects.postgresql.asyncpg import dialect
    from sqlalchemy.engine import make_url

    _, opts = dialect().create_connect_args(make_url(_async_url("postgres://u:p@db.example.com/app?sslmode=require")))

    assert opts["ssl"] == "require"
    assert opts["host"] == "db.example.com"


class TestProductionSetupWarnings:
    def test_no_warnings_outside_production(self, monkeypatch):
        monkeypatch.setattr(settings, "node_env", "development")
        monkeypatch.setattr(settings, "clerk_authorized_parties", "")
        monkeypatch.setattr(settings, "clerk_webhook_secret", "")

        assert settings.production_setup_warnings() == []

    def test_production_on_the_defaults_lists_every_warning(self, monkeypatch):
        """Reads the real defaults off the model: if CLERK_AUTHORIZED_PARTIES ever went back to "", its
        "development default" warning would disappear and this would fail."""
        _production(
            monkeypatch,
            cors_origins=_default("cors_origins"),
            clerk_authorized_parties=_default("clerk_authorized_parties"),
            contact_secret_key="change-me",  # the .env.example placeholder
        )

        assert settings.production_setup_warnings() == [
            CORS_DEFAULT_WARNING,
            PARTIES_DEFAULT_WARNING,
            WEAK_CONTACT_SECRET_WARNING,
        ]

    def test_production_with_an_empty_allowlist_warns(self, monkeypatch):
        """An empty CLERK_AUTHORIZED_PARTIES is the one default-adjacent state that doesn't fail closed."""
        _production(monkeypatch, clerk_authorized_parties="")

        assert settings.production_setup_warnings() == [PARTIES_EMPTY_WARNING]

    def test_production_with_real_values_has_no_warnings(self, monkeypatch):
        _production(monkeypatch)

        assert settings.production_setup_warnings() == []

    def test_production_with_an_empty_webhook_secret_warns(self, monkeypatch):
        _production(monkeypatch, clerk_webhook_secret="")

        assert settings.production_setup_warnings() == [WEBHOOK_EMPTY_WARNING]

    def test_a_short_contact_secret_warns_even_with_real_values(self, monkeypatch):
        """Unlike the defaults, a weak key doesn't fail closed: the API would encrypt and hash under it."""
        _production(monkeypatch, contact_secret_key="change-me")

        assert settings.production_setup_warnings() == [WEAK_CONTACT_SECRET_WARNING]

    def test_sslmode_require_without_a_root_cert_warns(self, monkeypatch):
        """The Neon-style URL: encrypted, but the server certificate is never checked."""
        _production(monkeypatch, database_url=REQUIRE_URL)

        assert settings.production_setup_warnings() == [SSLMODE_REQUIRE_WARNING]

    def test_sslmode_require_with_a_root_cert_does_not_warn(self, monkeypatch):
        _production(monkeypatch, database_url=REQUIRE_URL, database_ssl_root_cert="/certs/ca.pem")

        assert settings.production_setup_warnings() == []

    def test_verified_or_unencrypted_urls_do_not_warn(self, monkeypatch):
        """Only sslmode=require is the half-safe middle: verify-full checks the certificate, and no
        sslmode at all is a local/plain URL the operator asked for."""
        for url in (
            "postgresql://u:p@db.example.com/app?sslmode=verify-full",
            "postgresql://u:p@db.example.com/app?ssl=require",
            "postgresql://u:p@db.example.com/app",
        ):
            _production(monkeypatch, database_url=url)

            assert settings.production_setup_warnings() == [], url


def _settings(clerk_webhook_secret: str) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@h/db",
        clerk_secret_key="sk",
        clerk_jwt_key="",
        contact_secret_key="k",
        clerk_webhook_secret=clerk_webhook_secret,
        _env_file=None,
    )


class TestWebhookSecret:
    def test_an_empty_secret_is_allowed(self):
        """Local development without the webhook leaves it empty."""
        assert _settings("").clerk_webhook_secret == ""

    def test_the_documented_secret_shape_is_accepted(self):
        assert _settings(VALID_WEBHOOK_SECRET).clerk_webhook_secret == VALID_WEBHOOK_SECRET

    @pytest.mark.parametrize("secret", ["whsec_", "whsec_!!!not-base64!!!"])
    def test_an_unusable_secret_stops_the_boot(self, secret):
        """Both used to reach the router: a misleading 'bad signature' 400, and a masked 500."""
        with pytest.raises(pydantic.ValidationError, match="CLERK_WEBHOOK_SECRET"):
            _settings(secret)
