"""The app engine's asyncpg wiring (app/config/database.py): connect_args and verified TLS.

The command timeout is exercised on a throwaway engine against the test database. The suite's own
engines (conftest) get no timeout — only this module's throwaway engine can be cancelled, so the
timing assertion here can't make other tests flaky."""

import ssl
import time
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.config.database import build_connect_args, build_ssl_context
from app.tests.conftest import TEST_DATABASE_URL


class TestConnectArgs:
    def test_includes_the_command_timeout(self):
        args = build_connect_args(15)

        assert args["command_timeout"] == 15
        assert args["statement_cache_size"] == 0
        assert args["prepared_statement_cache_size"] == 0

    def test_a_zero_timeout_is_omitted(self):
        """asyncpg's own 'off' is its default (None): a command_timeout of 0 would be an *immediate*
        timeout there, so 0 must mean 'don't pass it'."""
        assert "command_timeout" not in build_connect_args(0)

    def test_without_an_ssl_context_the_url_stays_in_charge(self):
        """No context → no ssl in connect_args: asyncpg then follows async_database_url's ssl(=sslmode)."""
        assert "ssl" not in build_connect_args(15)

    def test_an_ssl_context_is_passed_through(self):
        ctx = ssl.create_default_context()

        assert build_connect_args(15, ctx)["ssl"] is ctx


async def test_a_command_timeout_cancels_a_running_query():
    """SELECT pg_sleep(3) under command_timeout=1 fails after ~1s, not 3s: the elapsed time is what
    proves the timeout fired instead of the sleep finishing. The TimeoutError is what a stuck query
    surfaces as through the app (masked 500 with the request ID) rather than pinning a worker."""
    engine = create_async_engine(TEST_DATABASE_URL, poolclass=NullPool, connect_args=build_connect_args(1))
    try:
        start = time.monotonic()
        with pytest.raises(TimeoutError):
            async with engine.connect() as conn:
                await conn.execute(text("SELECT pg_sleep(3)"))
        assert time.monotonic() - start < 1.5
    finally:
        await engine.dispose()


def _write_ca_bundle(path) -> str:
    """A self-signed root CA as a PEM file, the shape DATABASE_SSL_ROOT_CERT points at."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "amulock test root CA")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return str(path)


class TestSslContext:
    def test_no_root_cert_builds_no_context(self):
        """Empty → today's behavior: no context, the URL decides (sslmode=require, else asyncpg's prefer)."""
        assert build_ssl_context("") is None

    def test_a_root_cert_builds_a_verifying_context(self, tmp_path):
        ctx = build_ssl_context(_write_ca_bundle(tmp_path / "ca.pem"))

        # verify-full semantics: the chain and the hostname are both checked.
        assert ctx is not None
        assert ctx.verify_mode == ssl.CERT_REQUIRED
        assert ctx.check_hostname is True

    def test_the_context_trusts_the_bundle_not_the_system_store(self, tmp_path):
        """create_default_context(cafile=...) replaces the system store with the file, so the count
        here is the bundle's own (one CA), nothing picked up from the machine."""
        ctx = build_ssl_context(_write_ca_bundle(tmp_path / "ca.pem"))

        assert ctx.cert_store_stats()["x509_ca"] == 1
