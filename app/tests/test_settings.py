import pytest

from app.config.settings import _DEV_ORIGINS, Settings, settings

# What the documented generator prints: python -c "import secrets; print(secrets.token_urlsafe(32))".
STRONG_CONTACT_SECRET = "elcciE4uc9OJPVhC9OFOW_KoVKBZfrNSE1A6zWucg1c"
WEAK_CONTACT_SECRET_WARNING = (
    "CONTACT_SECRET_KEY is shorter than 32 characters; guest contacts would be encrypted and hashed "
    'under a guessable key. Generate one with: python -c "import secrets; print(secrets.token_urlsafe(32))"'
)


def _async_url(database_url: str) -> str:
    return Settings(database_url=database_url, clerk_secret_key="sk", contact_secret_key="k").async_database_url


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
    url = _async_url("postgresql://u:p@db.example.com/app?sslmode=require&channel_binding=require&application_name=x")

    assert url == "postgresql+asyncpg://u:p@db.example.com/app?application_name=x&ssl=require"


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

        assert settings.production_setup_warnings() == []

    def test_production_on_dev_defaults_lists_every_warning(self, monkeypatch):
        monkeypatch.setattr(settings, "node_env", "production")
        monkeypatch.setattr(settings, "cors_origins", _DEV_ORIGINS)
        monkeypatch.setattr(settings, "clerk_authorized_parties", _DEV_ORIGINS)
        monkeypatch.setattr(settings, "contact_secret_key", "change-me")  # the .env.example placeholder

        assert settings.production_setup_warnings() == [
            "CORS_ORIGINS is the development default; the Guest and Venue apps' origins will be rejected.",
            "CLERK_AUTHORIZED_PARTIES is the development default; every Clerk token will be rejected (401).",
            WEAK_CONTACT_SECRET_WARNING,
        ]

    def test_production_with_real_origins_has_no_warnings(self, monkeypatch):
        monkeypatch.setattr(settings, "node_env", "production")
        monkeypatch.setattr(settings, "cors_origins", "https://guest.amulock.example,https://venue.amulock.example")
        monkeypatch.setattr(settings, "clerk_authorized_parties", "https://venue.amulock.example")
        monkeypatch.setattr(settings, "contact_secret_key", STRONG_CONTACT_SECRET)

        assert settings.production_setup_warnings() == []

    def test_a_short_contact_secret_warns_even_with_real_origins(self, monkeypatch):
        """Unlike the other two, a weak key doesn't fail closed: the API would encrypt and hash under it."""
        monkeypatch.setattr(settings, "node_env", "production")
        monkeypatch.setattr(settings, "cors_origins", "https://guest.amulock.example,https://venue.amulock.example")
        monkeypatch.setattr(settings, "clerk_authorized_parties", "https://venue.amulock.example")
        monkeypatch.setattr(settings, "contact_secret_key", "change-me")

        assert settings.production_setup_warnings() == [WEAK_CONTACT_SECRET_WARNING]
