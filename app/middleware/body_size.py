"""Request body size limit (64 KiB) as JSON 413s. FastAPI's own `max_body_size` can't be used for
this: Starlette's body-limit middleware replaces every oversized request's response with a canned
plain-text "Content Too Large", bypassing the app's {"error", "message"} handlers."""

from starlette.exceptions import HTTPException
from starlette.requests import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.utils.errors import error_response

MAX_BODY_SIZE = 64 * 1024
BODY_TOO_LARGE_MESSAGE = "Request body is too large"


class BodySizeLimitMiddleware:
    """Rejects request bodies over `max_body_bytes` with 413 {"error": "ContentTooLargeError"}.

    A Content-Length over the limit is answered before the app runs (no body is read); chunked
    bodies are counted as they arrive and raise HTTPException(413) into the app, so the exception
    handlers format them the same way. Like Starlette's body limiter, it counts received bytes —
    a client can lie about Content-Length.
    """

    def __init__(self, app: ASGIApp, max_body_bytes: int = MAX_BODY_SIZE):
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_length = Headers(scope=scope).get("content-length")
        if content_length is not None and content_length.isdigit() and int(content_length) > self.max_body_bytes:
            await error_response(413, BODY_TOO_LARGE_MESSAGE)(scope, receive, send)
            return

        total = 0

        async def receive_with_limit() -> Message:
            nonlocal total
            message = await receive()
            if message["type"] == "http.request":
                total += len(message.get("body", b""))
                if total > self.max_body_bytes:
                    raise HTTPException(status_code=413, detail=BODY_TOO_LARGE_MESSAGE)
            return message

        await self.app(scope, receive_with_limit, send)
