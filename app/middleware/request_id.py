"""Request ID and access log middleware. Registered in app/main.py with `app.middleware("http")(...)`."""

import re
import time
import uuid

from fastapi import Request

from app.config.logging_config import logger, request_id_var

# An incoming ID (e.g. from the reverse proxy) is kept only if it's short and plain: it ends up in logs.
SAFE_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
# Guest and counter tokens in paths are secrets (holding one opens that claim), so logs mask them.
TOKEN_IN_PATH = re.compile(r"(?<=/)([vc])_[A-Za-z0-9_-]{22}(?=/|$)")  # a whole path segment


async def request_id_and_access_log(request: Request, call_next):
    """Give each request an ID, return it in the X-Request-ID header, and log one line per request."""
    incoming = request.headers.get("X-Request-ID", "")
    request_id = incoming if SAFE_REQUEST_ID.match(incoming) else uuid.uuid4().hex
    request_id_var.set(request_id)  # from here on, every log line of this request carries the ID

    started = time.perf_counter()
    response = await call_next(request)
    duration_ms = (time.perf_counter() - started) * 1000

    path = TOKEN_IN_PATH.sub(r"\1_***", request.url.path)
    logger.info("%s %s %s %.0fms", request.method, path, response.status_code, duration_ms)
    response.headers["X-Request-ID"] = request_id
    return response
