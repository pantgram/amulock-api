import pytest

from app.config.settings import Settings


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
