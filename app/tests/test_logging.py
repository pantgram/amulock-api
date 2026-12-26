import json
import logging

import pytest

from app.config.logging_config import JsonFormatter, RequestIdFilter, logger, request_id_var
from app.config.settings import settings
from app.tests.conftest import API


@pytest.fixture
def log_lines():
    """Messages logged on the "amulock" logger, with their request IDs. (It doesn't propagate to the
    root logger, so pytest's caplog can't see it; we attach our own handler instead.)"""
    lines: list[tuple[str, str]] = []

    class Collect(logging.Handler):
        def emit(self, record):
            lines.append((record.request_id, record.getMessage()))

    handler = Collect()
    handler.addFilter(RequestIdFilter())
    logger.addHandler(handler)
    yield lines
    logger.removeHandler(handler)


async def test_each_response_gets_a_new_request_id(client):
    first = await client.get(f"{API}/health")
    second = await client.get(f"{API}/health")
    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]


async def test_safe_incoming_request_id_is_kept_unsafe_one_replaced(client):
    kept = await client.get(f"{API}/health", headers={"X-Request-ID": "proxy-123"})
    replaced = await client.get(f"{API}/health", headers={"X-Request-ID": "bad id\nfake log line"})
    assert kept.headers["X-Request-ID"] == "proxy-123"
    assert replaced.headers["X-Request-ID"] != "bad id\nfake log line"


async def test_access_log_has_request_id_and_masks_guest_token(client, log_lines):
    token = "c_abcdefghijklmnopqrstu-"  # ends in "-": still masked
    response = await client.get(f"{API}/guest/claims/{token}")

    request_id, message = log_lines[-1]
    assert request_id == response.headers["X-Request-ID"]
    assert message.startswith(f"GET {API}/guest/claims/c_*** 404 ")
    assert token not in message


async def test_500_response_carries_request_id(client, venue_headers, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr("app.services.venue.list_events", boom)
    response = await client.get(f"{API}/venue/events", headers=venue_headers)
    assert response.status_code == 500
    assert response.headers["X-Request-ID"]


def test_log_level_applies_to_uvicorn_too():
    """Configured at import: _configure sets the level on the app's and uvicorn's loggers alike, so
    LOG_LEVEL governs uvicorn's lines too. The access logger stays disabled (the middleware logs the
    requests instead, with the tokens masked)."""
    level = logging.getLevelName(settings.log_level)

    assert logging.getLogger("amulock").getEffectiveLevel() == level
    assert logging.getLogger("uvicorn").getEffectiveLevel() == level
    assert logging.getLogger("uvicorn.access").disabled


def test_json_formatter():
    record = logging.LogRecord("amulock", logging.INFO, __file__, 1, "hello %s", ("world",), None)
    token = request_id_var.set("req-1")
    RequestIdFilter().filter(record)
    request_id_var.reset(token)

    entry = json.loads(JsonFormatter().format(record))
    assert entry.pop("timestamp")
    assert entry == {
        "level": "INFO",
        "logger": "amulock",
        "request_id": "req-1",
        "message": "hello world",
    }
