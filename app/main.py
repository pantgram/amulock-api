from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException

from app.api.v1 import router
from app.config.database import engine
from app.config.limiter import limiter
from app.config.logging_config import logger
from app.config.settings import settings
from app.middleware.body_size import BodySizeLimitMiddleware
from app.middleware.request_id import request_id_and_access_log
from app.utils.errors import (
    AppError,
    app_error_handler,
    generic_error_handler,
    http_exception_handler,
    rate_limit_handler,
    validation_error_handler,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    for warning in settings.production_setup_warnings():
        logger.warning(warning)
    logger.info("Application startup")
    yield
    logger.info("Application shutdown")
    await engine.dispose()


openapi_tags = [
    {"name": "Health", "description": "Service health checks"},
    {"name": "Guest", "description": "Guest app: claims opened from the venue QR (no auth)"},
    {"name": "Venue", "description": "Venue app: events, positions, drop-off and pickup (Clerk)"},
    {"name": "Webhooks", "description": "Clerk user lifecycle events (Svix-signed): venue account provisioning"},
]

app = FastAPI(title="Amulock API", version="0.1.0", lifespan=lifespan, openapi_tags=openapi_tags)
app.include_router(router, prefix="/api")
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, rate_limit_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)
app.add_exception_handler(AppError, app_error_handler)
app.add_exception_handler(Exception, generic_error_handler)
app.add_exception_handler(HTTPException, http_exception_handler)
# Registered first, so it runs innermost (before CORS is added, which wraps it): its 413 for an
# oversized body then passes through CORS and the access log like every response (CORS headers,
# X-Request-ID), and chunked bodies over the limit raise below the app's exception handlers, which
# format them as the same JSON. FastAPI's own max_body_size would answer canned plain text instead.
app.add_middleware(BodySizeLimitMiddleware)
app.add_middleware(
    CORSMiddleware,
    # A list, never a bare string: Starlette would match origins as substrings of it (and match nothing).
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],  # let browser apps read it
)

# Added last, so it runs first (outermost): CORS responses get a request ID too.
app.middleware("http")(request_id_and_access_log)
