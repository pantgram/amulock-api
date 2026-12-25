"""Logging: every line goes to stderr, as text (local) or JSON (production), tagged with the request ID.

Three ideas:
1. `request_id_var` holds the current request's ID. app/middleware/request_id.py sets it; a ContextVar
   keeps one value per request, even when many requests run at once.
2. `RequestIdFilter` copies that ID onto every log record, so the formatter can print it.
3. `JsonFormatter` turns a record into one JSON object per line, which log tools can search.
"""

import json
import logging
import sys
from contextvars import ContextVar
from datetime import datetime, timezone

from app.config.settings import settings

logger = logging.getLogger("amulock")

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")


class RequestIdFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = request_id_var.get()
        return True  # keep every record; we only add a field


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "request_id": record.request_id,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry)


def _configure() -> None:
    handler = logging.StreamHandler(sys.stderr)
    handler.addFilter(RequestIdFilter())
    if settings.log_format == "json":
        handler.setFormatter(JsonFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s"))

    # Our logger and uvicorn's ("uvicorn.error" passes its records up to "uvicorn") share the one handler
    # and the level: LOG_LEVEL applies to both. Uvicorn configures its loggers before importing the app,
    # so this re-handling wins.
    for name in ("amulock", "uvicorn"):
        named = logging.getLogger(name)
        named.handlers = [handler]
        named.propagate = False
        named.setLevel(settings.log_level)

    # uvicorn's access log prints raw paths, which contain guest tokens. The middleware logs requests
    # instead, with the tokens masked.
    logging.getLogger("uvicorn.access").disabled = True


_configure()
