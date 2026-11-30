import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1 import admin, cart, legal, orders, products, users
from app.core import probes
from app.core.access_log import AccessLogMiddleware
from app.core.body_limit import BodySizeLimitMiddleware
from app.core.config import settings
from app.core.database import async_engine, engine
from app.core.errors import check_patch_media_type, register_error_handlers
from app.core.forwarded import ForwardedClientMiddleware
from app.core.head import HeadMiddleware
from app.core.logging_config import setup_logging
from app.core.openapi import install_problem_media_type, operation_id
from app.core.overload import InFlightLimitMiddleware
from app.core.rate_limit import RateLimitFieldsMiddleware, rate_limit
from app.core.request_context import RequestContextMiddleware
from app.core.security_headers import SecurityHeadersMiddleware, server_error_handler
from app.core.text_input import reject_unusable_text
from app.services.redis_async import close_async_redis

logger = logging.getLogger(__name__)


def _log_startup() -> None:
    # Written after setup_logging(), from lifespan, so the JSON handler is
    # already in place. The last two lines mirror the middleware decisions in
    # create_app(); logging them at startup keeps them in the event stream.
    logger.info("Initializing FastAPI application")
    logger.info("Configuring FastAPI middleware, CORS, and rate limiting")
    logger.info("Initializing FastAPI application with rate limiting")
    if settings.MAX_IN_FLIGHT_REQUESTS:
        logger.info("Limiting in-flight requests to %s per worker", settings.MAX_IN_FLIGHT_REQUESTS)
    logger.debug("Configuring CORS with origins: %s", settings.BACKEND_CORS_ORIGINS)


def cleanup():
    logger.info("Starting graceful shutdown...")


    try:
        logger.info("Closing database connections...")
        engine.dispose()
        logger.info("Database connections closed successfully")
    except Exception as e:  # noqa: BLE001 - shutdown goes on whatever one step raises
        logger.error("Error closing database connections: %s", e)

    logger.info("Graceful shutdown completed")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Logging is configured here, when the application starts, not at import
    # of this module: the factory can be used (tests, scripts) without
    # touching the process-wide logging setup.
    setup_logging()
    _log_startup()

    yield
    logger.info("FastAPI shutdown event triggered")
    cleanup()
    # Not in cleanup(): disposing the async engine has to be awaited.
    await async_engine.dispose()
    # The async Redis client (rate limiter, auth dependencies) belongs to
    # this worker's event loop, which is the loop this handler runs on.
    try:
        await close_async_redis()
        logger.info("Async Redis connections closed successfully")
    except Exception as e:  # noqa: BLE001 - shutdown goes on whatever one step raises
        logger.error("Error closing async Redis connections: %s", e)


async def health_check(request: Request):
    """Liveness and readiness in one: 200 when the database and Redis both
    answer, 503 otherwise, which is what the Docker healthchecks look at.
    Public and not rate limited, so it says nothing about the deployment:
    no version, no environment, no error text."""
    logger.debug("Health check endpoint called")
    database_up, redis_up = await asyncio.gather(
        probes.database_is_up(probes.READINESS_TIMEOUT_SECONDS),
        probes.redis_is_up(probes.READINESS_TIMEOUT_SECONDS),
    )
    health_status = {
        "status": "healthy" if database_up and redis_up else "degraded",
        "services": {
            "database": "healthy" if database_up else "unhealthy",
            "redis": "healthy" if redis_up else "unhealthy",
        }
    }

    status_code = 200 if health_status["status"] == "healthy" else 503
    logger.info("Health check completed with status: %s", health_status['status'])
    return probes.probe_response(
        request, health_status, status_code,
        headers={"Retry-After": "5"} if status_code == 503 else None,
    )


def create_app() -> FastAPI:
    """Build and return a fully configured application.

    Each call returns an independent app; nothing is shared through module
    state except the process-wide resources (database engine, Redis client,
    settings) the application itself uses.
    """
    # The interactive docs and the OpenAPI schema describe every route, the
    # admin ones included, to anyone who asks. Useful while building against
    # the API, not something a production shop needs to publish: there all
    # three answer 404 (with openapi_url None, FastAPI serves no docs at all).
    docs_published = settings.ENVIRONMENT != "production"

    app = FastAPI(
        lifespan=lifespan,
        title=settings.PROJECT_NAME,
        description=(
            "E-commerce backend API with FastAPI.\n\n"
            "Every timestamp is UTC (RFC 3339, written with a Z suffix). "
            "Deleting an account and exporting its data are requests made with "
            "POST /legal/data-request (request_type deletion or export), not a DELETE of /users/me."
        ),
        version=settings.VERSION,
        generate_unique_id_function=operation_id,
        openapi_tags=[
            {"name": "users", "description": "Registration, login, tokens, the signed-in account, its addresses and orders."},
            {"name": "catalog", "description": "Public product, variant and category browsing and search."},
            {"name": "cart", "description": "The cart of an account or of a guest (cookie), pricing and validation."},
            {"name": "orders", "description": "Checkout, payment (PaymentIntent and Checkout Session), refunds and the Stripe webhook."},
            {"name": "admin", "description": "Administrator operations: catalog management, orders, payments, reconciliation, webhook events."},
            {"name": "legal", "description": "Legal documents, consent and GDPR data requests."},
            {"name": "health", "description": "Liveness and readiness probes, public and not rate limited."},
        ],
        docs_url=f"{settings.API_V1_STR}/docs" if docs_published else None,
        redoc_url="/redoc" if docs_published else None,
        openapi_url=f"{settings.API_V1_STR}/openapi.json" if docs_published else None,
        # Rate limiting (app/core/rate_limit.py), declared once for every route.
        # A dependency, not a middleware: it runs after routing, so it knows the
        # route template it is counting for, and its 429 is an ordinary
        # HTTPException handled like any other. (As a middleware it sat outside
        # Starlette's ExceptionMiddleware and had to turn its own exception into
        # a response by hand; before that was noticed, every 429 came out as a
        # 500.)
        # Then the path, query and form parameters are checked for text the
        # database cannot store (app/core/text_input.py), followed by media-type
        # validation for PATCH requests (RFC 5789, app/core/errors.py).
        dependencies=[
            Depends(rate_limit),
            Depends(reject_unusable_text),
            Depends(check_patch_media_type),
        ],
    )

    register_error_handlers(app)
    install_problem_media_type(app)

    # HEAD runs as GET without a body (RFC 9110 9.3.2); innermost (app/core/head.py).
    app.add_middleware(HeadMiddleware)

    # The RateLimit fields of a counted request on every response it gets, 4xx
    # included (app/core/rate_limit.py).
    app.add_middleware(RateLimitFieldsMiddleware)

    # Registered right after HeadMiddleware, so it sits just outside it: the
    # 413 then passes back out through the security-headers and CORS layers like
    # any other response. Nothing outside it reads the body (the rate limiter is
    # a route dependency, not a middleware), and the in-flight limiter sits
    # outside it, so a request that is shed never gets this far.
    app.add_middleware(BodySizeLimitMiddleware, limit=settings.MAX_REQUEST_BODY_BYTES)

    # X-Forwarded-For -> request.client, by TRUSTED_PROXIES and nothing else,
    # however the server was started (app/core/forwarded.py).
    app.add_middleware(ForwardedClientMiddleware)

    # Outside everything but CORS, request-id and security headers: a request
    # that is going to be shed should cost nothing - no rate-limit Redis call.
    if settings.MAX_IN_FLIGHT_REQUESTS:
        app.add_middleware(InFlightLimitMiddleware, limit=settings.MAX_IN_FLIGHT_REQUESTS)

    # Just outside the in-flight limit, so the shed 503 carries the CORS headers: a
    # browser client would otherwise see an opaque network error, not the 503 and its
    # Retry-After. A shed request still costs only this layer's origin check.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.BACKEND_CORS_ORIGINS,
        allow_credentials=True,
        # The methods the routes use and the request headers they read
        # (Authorization, Idempotency-Key); Content-Type is always allowed by
        # Starlette, listed for the reader. Retry-After (429, 503) is exposed so
        # a browser client can back off. Starlette: credentials and "*" do not mix.
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "If-Match", "If-None-Match", "X-Request-ID"],
        expose_headers=["Retry-After", "X-Request-ID", "RateLimit", "RateLimit-Policy", "ETag", "Location"],
    )

    # Request id + traceparent, just inside the security headers and outside the
    # CORS and in-flight layers: the shed 503, the 404 and the 413 carry X-Request-ID and
    # every log record has the ids (app/core/request_context.py). The 500 gets
    # it in server_error_handler. Just inside it, the JSON access line of every
    # request, shed and 404 ones included (app/core/access_log.py).
    app.add_middleware(AccessLogMiddleware)
    app.add_middleware(RequestContextMiddleware)

    # Security headers on every response, the shed 503 and the 500 for an
    # unhandled exception included (app/core/security_headers.py). Added after
    # the in-flight limit so it is the outermost user middleware.
    app.add_middleware(SecurityHeadersMiddleware)

    app.add_exception_handler(Exception, server_error_handler)

    # No custom SIGINT/SIGTERM handlers here: uvicorn's own Server already
    # installs signal handlers for both signals and performs a graceful
    # shutdown - it stops accepting new connections, lets in-flight requests
    # finish (up to its graceful-shutdown timeout), *then* runs the ASGI
    # lifespan "shutdown" phase, which is what runs the lifespan handler above.
    # Registering our own signal.signal() handlers here previously raced with
    # that: our handler called sys.exit(0) as soon as cleanup() returned, with
    # no regard for requests still in flight, and could run before or instead
    # of uvicorn's own handler depending on import timing. That's strictly worse
    # than doing nothing and letting uvicorn's handling (which this app already
    # relies on via the shutdown event) do its job.
    app.include_router(users.router, prefix=settings.API_V1_STR)
    app.include_router(products.router, prefix=settings.API_V1_STR)
    app.include_router(orders.router, prefix=settings.API_V1_STR)
    app.include_router(cart.router, prefix=settings.API_V1_STR)
    app.include_router(admin.router, prefix=settings.API_V1_STR)
    app.include_router(legal.router, prefix=settings.API_V1_STR)

    app.get("/health", tags=["health"], responses=probes.probe_responses(probes.HealthBody))(health_check)
    app.head("/health", include_in_schema=False)(health_check)

    app.include_router(probes.router)

    return app


app = create_app()
