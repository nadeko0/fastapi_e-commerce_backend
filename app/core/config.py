import ipaddress
import logging
from pathlib import Path
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    BeforeValidator,
    Field,
    SecretStr,
    TypeAdapter,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app import __version__
from app.core.currencies import (
    STRIPE_PRESENTMENT_CURRENCIES,
    THREE_DECIMAL_CURRENCIES,
    WHOLE_UNITS_ONLY_CURRENCIES,
    ZERO_DECIMAL_CURRENCIES,
)

logger = logging.getLogger(__name__)


def _split_comma_separated(v: str | list[str]) -> list[str]:
    # Shared by plain-string-list env settings (TRUSTED_PROXIES): see the
    # longer NoDecode explanation on BACKEND_CORS_ORIGINS below - same
    # underlying pydantic-settings behavior, same fix.
    if isinstance(v, str):
        if not v.strip():
            return []
        if v.startswith("["):
            import json
            parsed: list[str] = json.loads(v)
            return parsed
        return [i.strip() for i in v.split(",") if i.strip()]
    return v


# A list setting given as a comma-separated env string (or a JSON list).
# NoDecode: see the explanation on BACKEND_CORS_ORIGINS below.
CommaSeparated = Annotated[list[str], NoDecode, BeforeValidator(_split_comma_separated)]

_HTTP_URL = TypeAdapter(AnyHttpUrl)
_DEFAULT_PORTS = {"http": 80, "https": 443}


def _to_origin(value: str) -> str:
    # The origin serialization of the Fetch standard: scheme://host[:port],
    # no path. That is what a browser sends in the Origin header and what
    # Starlette's CORSMiddleware compares, as an exact string, with
    # allow_origins. Pydantic's AnyHttpUrl str() adds a "/" to a URL without
    # a path ("http://localhost:3000/"), which never equals an Origin header.
    url = _HTTP_URL.validate_python(value)
    if url.path not in (None, "", "/") or url.query or url.fragment or url.username or url.password:
        raise ValueError(
            f"{value!r} is not an origin: use scheme://host[:port] with no path, query, fragment or credentials"
        )
    # Pydantic already gives an IPv6 host in brackets ("[::1]").
    host = url.host
    port = "" if url.port in (None, _DEFAULT_PORTS[url.scheme]) else f":{url.port}"
    return f"{url.scheme}://{host}{port}"


# A rate limit setting: "N/period" with period second, minute, hour or day,
# optionally a multiple of it: "300/minute", "5/second", "10/15 minutes".
# Groups: count, multiple (optional), unit. Parsed by parse_rate in
# app/core/rate_limit.py.
RATE_LIMIT_PATTERN = r"^([1-9]\d*)/(?:([1-9]\d*) ?)?(second|minute|hour|day)s?$"


# Secrets are checked (Settings.check_deployment_settings) everywhere but here: on a
# developer's machine and in the test suite the .env.example placeholders
# are fine.
_BCRYPT_MIN_ROUNDS_DEPLOYED = 12
_UNDEPLOYED_ENVIRONMENTS = frozenset({"development", "test"})
# An HMAC key at least as long as the hash it keys (RFC 7518 3.2). 64 bytes,
# what .env.example's `openssl rand -hex 32` produces, satisfies all three.
_JWT_KEY_MIN_BYTES = {"HS256": 32, "HS384": 48, "HS512": 64}
# What the values in .env.example and the built-in Stripe defaults are made
# of. A secret containing one of these was copied, not generated.
_PLACEHOLDER_MARKERS = ("change-me", "changeme", "placeholder")
# The repository's own mock Stripe values, whatever follows the prefix.
_PLACEHOLDER_PREFIXES = ("sk_test_mock", "whsec_mock")
# Their defaults are invented; a deployment should say who runs the store.
_STORE_DETAIL_SETTINGS = (
    "COMPANY_EMAIL", "COMPANY_ADDRESS", "COMPANY_VAT", "DPO_NAME", "DPO_EMAIL", "ADMIN_EMAIL",
)


def _looks_like_placeholder(value: str) -> bool:
    folded = value.casefold()
    return folded.startswith(_PLACEHOLDER_PREFIXES) or any(
        marker in folded for marker in _PLACEHOLDER_MARKERS
    )


class Settings(BaseSettings):
    PROJECT_NAME: str = "E-commerce Backend"
    # Read from pyproject.toml (see app/__init__.py). ClassVar, not a field,
    # so a VERSION environment variable cannot override it.
    VERSION: ClassVar[str] = __version__
    API_V1_STR: str = "/api/v1"
    # No default: this setting changes security behaviour (docs published,
    # debug, plain http), so a deployment that forgets it must fail at
    # startup instead of running as development.
    ENVIRONMENT: Literal["development", "test", "staging", "production"]
    DEBUG: bool = False
    # Threshold of the application's own loggers ("app.*"). Third-party
    # loggers keep their own levels. DEBUG is refused outside development
    # and test: it would put request detail in logs that outlive the request.
    LOG_LEVEL: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    # JSON lines always go to stdout (Twelve-Factor XI). Set LOG_FILE to also
    # keep a rotating copy in that file (relative to the working directory);
    # unset, or empty, writes no file.
    LOG_FILE: str | None = None

    # Every interface of the container: Docker's port mapping and the host's
    # firewall decide what is reachable from outside, not this bind.
    HOST: str = "0.0.0.0"  # noqa: S104
    PORT: int = 8000
    WORKERS: int = Field(4, ge=1)

    # NoDecode: pydantic-settings' default env-var handling for any "complex"
    # (list/dict/etc) field type is to run the raw env string through
    # json.loads() *before* pydantic validation ever sees it, regardless of
    # whether the value looks like JSON. Without NoDecode, both an empty
    # string and .env.example's own documented comma-separated format
    # (BACKEND_CORS_ORIGINS=http://a.com,http://b.com) raised a raw
    # json.JSONDecodeError/SettingsError at process startup, before the
    # validator below - which exists specifically to handle the
    # comma-separated case - ever ran. Confirmed by actually deploying the
    # Docker image, not just running the local test suite (which never sets
    # this env var and so never exercised the parsing path at all).
    BACKEND_CORS_ORIGINS: Annotated[
        CommaSeparated, AfterValidator(lambda origins: [_to_origin(o) for o in origins])
    ] = []

    JWT_SECRET_KEY: SecretStr
    JWT_ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"
    # bcrypt cost factor. 12 (bcrypt's own default) is the deliberately slow,
    # brute-force-resistant setting production must use. Tests don't need
    # that security margin and pay real wall-clock cost for it (~400ms per
    # hash at 12 rounds) - tests/conftest.py overrides this via
    # BCRYPT_ROUNDS=4 to keep the suite fast without weakening production.
    # bcrypt accepts 4 to 31; a deployment must not go below 12. The upper
    # bound is 15, not bcrypt's 31: each step doubles the cost, so a typo such
    # as 20 (~2 minutes a hash at 12 = 0.3 s) would make every login a
    # self-inflicted denial of service. 15 is already ~2.4 s a hash.
    BCRYPT_ROUNDS: int = Field(12, ge=4, le=15)
    # How many bcrypt operations one worker process runs at the same time
    # (the rest wait their turn without blocking anything else). Unset keeps
    # the built-in default of 4 x CPU count per worker - see
    # _get_bcrypt_semaphore in app/core/password_hashing.py. With several workers
    # that default multiplies: 4 workers on 4 cores admit 64 hashes at once,
    # far more than the cores can run, so a burst of logins slows every
    # request on the machine. Set it to about CPU count / WORKERS to keep
    # bcrypt from taking more than the cores there are.
    BCRYPT_MAX_CONCURRENCY: int | None = Field(None, ge=1)
    # How long a request waits for one of those slots before it is answered
    # 503 with Retry-After. The wait used to be unbounded: under a login
    # flood every request queued until the client or the proxy gave up,
    # still holding its place in the queue.
    BCRYPT_WAIT_TIMEOUT_SECONDS: float = Field(10.0, gt=0)
    # Bounded, as the two below: a typo made tokens that never expire in
    # practice, or that had expired when they were issued.
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(15, ge=1, le=60)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(7, ge=1, le=30)
    # How long a login's session lasts at most, however often its refresh
    # token is rotated: every rotated token expires by then, and a refresh
    # after it is refused like an expired token (log in again). Without it a
    # session refreshed at least every REFRESH_TOKEN_EXPIRE_DAYS, a stolen
    # one included, never ended. At least REFRESH_TOKEN_EXPIRE_DAYS.
    REFRESH_SESSION_MAX_DAYS: int = Field(30, ge=1, le=90)

    @field_validator("REFRESH_SESSION_MAX_DAYS")
    @classmethod
    def session_outlasts_one_refresh_token(cls, v: int, info: ValidationInfo) -> int:
        token_days = info.data.get("REFRESH_TOKEN_EXPIRE_DAYS")
        if token_days is not None and v < token_days:
            raise ValueError("REFRESH_SESSION_MAX_DAYS must be at least REFRESH_TOKEN_EXPIRE_DAYS")
        return v
    # How long a password-reset link works. It was 24 hours, hard-coded: a
    # day for a link that travels in a URL (proxy logs, browser history,
    # Referer) to be found and used. An hour is enough to open an email;
    # a new link is one request away.
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = Field(60, ge=1)

    POSTGRES_SERVER: str
    POSTGRES_USER: str
    POSTGRES_PASSWORD: SecretStr
    POSTGRES_DB: str
    POSTGRES_PORT: int = Field(5432, ge=1, le=65535)
    # A SecretStr as a whole: the URL carries the database password. Always
    # set: when the environment does not give it, assemble_db_connection
    # builds it from the POSTGRES_* settings before validation.
    DATABASE_URI: SecretStr
    SQL_DEBUG: bool = False

    # At least 1, and no negative overflow: SQLAlchemy reads a size of 0 and
    # an overflow of -1 as "no limit".
    DB_POOL_SIZE: int = Field(10, ge=1)
    # 10 + 5 per engine. There are two engines per worker (sync and async,
    # app/core/database.py), so a worker can open up to 30 connections and
    # four workers 120: size Postgres' max_connections for WORKERS x 2 x
    # (DB_POOL_SIZE + DB_MAX_OVERFLOW), plus Celery. docker-compose.yml sets
    # 200. The overflow used to be 20 (60 per worker), which four workers
    # could not fit into Postgres' default of 100; a load test hit exactly
    # that ("too many clients already").
    DB_MAX_OVERFLOW: int = Field(5, ge=0)
    DB_POOL_TIMEOUT: int = Field(30, ge=1)
    DB_POOL_PRE_PING: bool = True
    # -1: never recycle.
    DB_POOL_RECYCLE: int = Field(3600, ge=-1)

    @model_validator(mode="after")
    def apply_environment_defaults(self) -> "Settings":
        # A developer's machine gets smaller defaults and auto-reload. Only
        # defaults: a value that was set is kept, so the configuration does
        # what it says.
        if self.ENVIRONMENT == "development":
            for name, value in (("DEBUG", True), ("WORKERS", 1), ("DB_POOL_SIZE", 5)):
                if name not in self.model_fields_set:
                    setattr(self, name, value)
        # The one value that is not taken as given: DEBUG is auto-reload
        # (main.py). A warning, not a refusal, so that a deployment carrying
        # the line keeps starting.
        elif self.DEBUG and self.ENVIRONMENT != "test":
            logger.warning("DEBUG=True is ignored with ENVIRONMENT=%s", self.ENVIRONMENT)
            self.DEBUG = False
        return self

    @model_validator(mode="before")
    @classmethod
    def assemble_db_connection(cls, data: Any) -> Any:
        if not isinstance(data, dict) or data.get("DATABASE_URI"):
            return data
        password = data.get("POSTGRES_PASSWORD")
        if isinstance(password, SecretStr):
            password = password.get_secret_value()
        from sqlalchemy.engine import URL

        return {
            **data,
            "DATABASE_URI": URL.create(
                "postgresql+psycopg",
                username=data.get("POSTGRES_USER"),
                password=password,
                host=data.get("POSTGRES_SERVER"),
                port=data.get("POSTGRES_PORT"),
                database=data.get("POSTGRES_DB"),
            ).render_as_string(hide_password=False),
        }

    REDIS_HOST: str
    REDIS_PORT: int = 6379
    REDIS_PASSWORD: SecretStr | None = None
    REDIS_DB: int = 0
    REDIS_POOL_SIZE: int = Field(50, ge=1)
    REDIS_POOL_TIMEOUT: int = Field(20, ge=1)
    # Seconds a Redis command may wait for its answer, and for the connection
    # to open, in both application clients (app/services/redis.py,
    # app/services/redis_async.py). Without them redis-py 8's default of 5 s
    # applied: with Redis frozen, every request that touched it waited 5 s per
    # command while holding its database transaction open (chaos run
    # 2026-11, F-CHAOS-1). Every command the application sends is O(1) or a
    # short Lua script, answered in well under a millisecond on a healthy
    # Redis, so 1 s is far above a slow answer and short enough that a dead
    # Redis is noticed before callers pile up. Celery's broker connection has
    # its own (longer) timeouts in app/tasks.py: its worker polls with a 1 s
    # blocking read.
    REDIS_SOCKET_TIMEOUT: float = Field(1.0, gt=0)
    REDIS_SOCKET_CONNECT_TIMEOUT: float = Field(1.0, gt=0)

    # How long a cart lives after its last write. The only source of the
    # TTL (RedisService._cart_ttl). It was 7 while a cart displayed the
    # prices recorded when its lines were added, to bound how stale those
    # could get; the cart is now priced from the catalog on every request,
    # so it can be kept for as long as is useful to the customer.
    REDIS_CART_TTL_DAYS: int = Field(30, ge=1)
    # The same for the cart of a visitor who is not logged in: how long it
    # lives after its last write, and the only source of that TTL. It is
    # also the Max-Age of the cookie carrying the cart's identifier, so the
    # two expire together. Shorter than an account's cart on purpose: anyone
    # can create one without an account, it is reachable by whoever holds
    # its identifier, and it only has to last until the visitor logs in.
    REDIS_GUEST_CART_TTL_DAYS: int = Field(7, ge=1)
    # The most distinct lines (product, or product + variant) a cart can
    # hold for an account. It bounds the size of the
    # Redis value and of the IN list in the catalog query that prices a
    # cart, both of which a caller could otherwise grow without limit. Far above what a real basket contains; quantities per line are
    # bounded by stock, not by this.
    CART_MAX_LINES: int = Field(100, ge=1)
    # The same for a guest. Lower, because anyone can create guest carts and
    # they share Redis with the logins and the Celery queue. At 20 lines a cart
    # takes about 2.5 KB, so the RATE_LIMIT_GUEST_CART an address may open in
    # REDIS_GUEST_CART_TTL_DAYS stay below the 64 MB Redis of the demo server:
    # raising one of the three needs a look at the others.
    GUEST_CART_MAX_LINES: int = Field(20, ge=1)
    # Whether the guest cart cookie is sent with the Secure attribute (and,
    # with it, under the __Host- name prefix). True everywhere a browser
    # reaches the API over https, which is everywhere but a developer's
    # machine: set it to false only to work over plain http locally.
    GUEST_CART_COOKIE_SECURE: bool = True
    REDIS_PRODUCT_CACHE_TTL_HOURS: int = Field(1, ge=1)

    # Rate limiting settings
    # Reverse proxies/load balancers allowed to set X-Forwarded-For: single
    # addresses ("10.0.0.5") and networks in CIDR form ("10.0.0.0/8",
    # "fd00::/8"), comma-separated. Empty by default: with no trusted proxy
    # in front, X-Forwarded-For is attacker-controlled and is ignored in
    # favor of the socket peer address. When the peer is trusted, the client
    # is the rightmost X-Forwarded-For entry that is not itself trusted (see
    # client_address in app/core/rate_limit.py). Behind a proxy this MUST be
    # set, or every visitor shares the proxy's rate-limit counters.
    TRUSTED_PROXIES: CommaSeparated = []

    # Per worker process. Unset (the default) means no limit, which is the
    # behaviour this app always had. When set, a request arriving while this
    # many are already in progress gets an immediate 503 instead of joining
    # them - see app/core/overload.py for why that matters here and how to
    # size it against DB_POOL_SIZE + DB_MAX_OVERFLOW.
    MAX_IN_FLIGHT_REQUESTS: int | None = Field(None, ge=1)

    # Largest request body accepted, in bytes; bigger gets 413 (RFC 9110,
    # section 15.5.14) without being read - see app/core/body_limit.py. The
    # largest legitimate bodies are a product with its images and
    # characteristics and a Stripe event (snapshot events carry the full
    # object; Stripe documents no maximum, its own sample handler caps at
    # 64 KiB), both a few KiB. 1 MiB leaves a wide margin.
    MAX_REQUEST_BODY_BYTES: int = Field(default=1_048_576, gt=0)

    # Kill switch for everything in app/core/rate_limit.py: the per-request
    # limits and the failed-login counter. Off means no request is ever
    # answered 429 by it and Redis is not asked.
    RATE_LIMIT_ENABLED: bool = True
    # The limits, as "N/period" (RATE_LIMIT_PATTERN above; a value that does
    # not match stops the application at startup). Each is counted per
    # operation (method + route template) and per caller. Which route uses
    # which: _ROUTE_LIMITS in app/core/rate_limit.py. Mirrored in
    # .env.example.
    #
    # Every route not named below. Per user when the request carries a
    # valid access token, otherwise per client address.
    RATE_LIMIT_DEFAULT: str = Field("300/minute", pattern=RATE_LIMIT_PATTERN)
    # Product search, the costliest read. Per user or address, as above.
    RATE_LIMIT_SEARCH: str = Field("60/minute", pattern=RATE_LIMIT_PATTERN)
    # Register, login, password-reset request, reset/verification token
    # submit, verification resend. Always per client address.
    RATE_LIMIT_AUTH: str = Field("20/minute", pattern=RATE_LIMIT_PATTERN)
    # Creating an order, paying, opening a checkout session. Per user.
    RATE_LIMIT_CHECKOUT: str = Field("10/minute", pattern=RATE_LIMIT_PATTERN)
    # Consent changes, one shared count per user: every POST /legal/consent
    # and every PATCH/PUT /users/me that changes marketing_consent. Each
    # change adds an entry to the user's consent history, which is never
    # trimmed (evidence of consent, GDPR Art. 7(1)).
    RATE_LIMIT_CONSENT: str = Field("10/hour", pattern=RATE_LIMIT_PATTERN)
    # Failed logins, two counts (see "Failed logins" in app/core/rate_limit.py).
    # A successful login or a completed password reset clears them.
    # The hard lock: failed logins for one email from one client address.
    # After this many in the period, that address cannot log in to that
    # email until the period is over; the owner, elsewhere, still can.
    RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS: str = Field(
        "10/15 minutes", pattern=RATE_LIMIT_PATTERN
    )
    # The backstop against guessing spread over many addresses: failed
    # logins for one email from anywhere. Far looser than the hard lock, so
    # that locking an owner out takes many addresses, not one.
    RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL: str = Field("100/hour", pattern=RATE_LIMIT_PATTERN)
    # Renamed: it was the per-email count, which let one address lock any
    # account. Refused rather than silently ignored, so that a deployment
    # still setting it learns that its value no longer applies.
    RATE_LIMIT_LOGIN_FAILURES: str | None = None

    @field_validator("RATE_LIMIT_LOGIN_FAILURES")
    @classmethod
    def reject_renamed_login_failures(cls, v: str | None) -> None:
        if v is not None:
            raise ValueError(
                "RATE_LIMIT_LOGIN_FAILURES was split into "
                "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS and "
                "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL; set those instead"
            )
        return
    # New guest carts per client address. Not a limit on requests: adding
    # to a cart that already exists is not counted, only the add that has
    # to open a new one (app/api/v1/cart.py). Each new cart is a Redis key
    # that lives for REDIS_GUEST_CART_TTL_DAYS, so without this a client
    # that never sends the cookie back leaves one behind per request. A
    # visitor needs one; the margin is for many visitors behind one address
    # (an office, a carrier's NAT).
    RATE_LIMIT_GUEST_CART: str = Field("100/hour", pattern=RATE_LIMIT_PATTERN)

    # Essential GDPR Settings
    USER_DATA_RETENTION_DAYS: int = Field(365, ge=1)
    # There is no DATA_ENCRYPTION_KEY: the application encrypts no field
    # itself (personal data is protected by the database volume's disk
    # encryption and TLS to the database). One used to be required at
    # startup and was never used, which suggested otherwise. A leftover
    # line in an old .env is ignored like any unknown variable.
    GDPR_EXPORT_EXPIRY_HOURS: int = Field(24, ge=1)
    # Relative to the working directory, /app/exports in the image; shared by api and celery-worker through a named volume
    GDPR_EXPORT_DIR: Path = Path("exports")
    # How long an Idempotency-Key is honoured (draft-ietf-httpapi-idempotency-
    # key-header-08, section 2.3: define the expiry policy and publish it).
    # 24 hours is Stripe's: it prunes its own keys once they are at least
    # that old (https://docs.stripe.com/api/idempotent_requests). Past it the
    # same value is a new key; see app.services.orders.clear_expired_idempotency_keys.
    IDEMPOTENCY_KEY_TTL_HOURS: int = Field(24, ge=1)
    # Grace period between a user requesting erasure (Art. 17) and the
    # scheduled hard delete.
    DATA_DELETION_GRACE_PERIOD_DAYS: int = Field(1, ge=0)

    # Company Information (MVP)
    COMPANY_EMAIL: str = "contact@yourcompany.com"
    COMPANY_ADDRESS: str = "Your Company Address, EU"  # Required for EU compliance
    COMPANY_VAT: str = "EU VAT Number"  # Required for EU business
    DPO_NAME: str = "Data Protection Officer"
    DPO_EMAIL: str = "dpo@yourcompany.com"
    TECHNICAL_CONTACT: str = "Technical Support"
    # Recipient for the check_low_stock Celery task's alert email
    # (app/tasks.py) - referenced there but never defined here, so that
    # task raised AttributeError every time it ran (scheduled every 4h).
    ADMIN_EMAIL: str = "admin@yourcompany.com"

    # Directory containing custom legal Markdown documents
    # (privacy-policy.md, terms-of-service.md, cookie-policy.md); when unset,
    # the built-in templates under app/legal/ are used.
    LEGAL_DOCS_DIR: str | None = None

    # Email Settings
    SMTP_HOST: str
    SMTP_PORT: int = 587
    SMTP_USER: str
    SMTP_PASSWORD: SecretStr
    SMTP_TIMEOUT_SECONDS: int = Field(10, ge=1)
    # STARTTLS checks the server certificate and host name against the system
    # CAs (or SSL_CERT_FILE / SSL_CERT_DIR). false skips the check, for a local
    # mail catcher with a self-signed certificate (Mailpit); staging and
    # production refuse it (check_deployment_settings).
    SMTP_TLS_VERIFY: bool = True
    EMAILS_FROM_EMAIL: str
    EMAILS_FROM_NAME: str
    EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS: int = Field(48, ge=1)
    # Which EmailProvider app.services.email.get_email_provider() hands out:
    # "smtp" actually sends via SMTP_HOST; "logging" only logs and never
    # touches the network - used by tests/local dev so they don't need a real
    # SMTP server. Production refuses "logging" (check_deployment_settings).
    EMAIL_PROVIDER: Literal["smtp", "logging"] = "smtp"

    # Which PaymentProvider app.services.payment.get_payment_provider()
    # hands out: "mock" is the in-process StripePaymentProvider, which
    # never moves money (it confirms with a successful test card when no
    # card token is sent); "stripe" is LiveStripePaymentProvider, real
    # calls to api.stripe.com with STRIPE_SECRET_KEY. Production refuses
    # the mock (check_deployment_settings below).
    PAYMENT_PROVIDER: Literal["mock", "stripe"] = "mock"
    # The defaults are the repository's placeholders, published in
    # .env.example: fine for the mock, which makes no network call and is
    # only ever sent webhooks signed by the tests, and refused in
    # production, where anyone who has read the repository could sign a
    # webhook with them.
    STRIPE_SECRET_KEY: SecretStr = SecretStr("sk_test_mock_placeholder")
    STRIPE_WEBHOOK_SECRET: SecretStr = SecretStr("whsec_mock_placeholder")
    STRIPE_WEBHOOK_TOLERANCE_SECONDS: int = Field(300, ge=1)
    # The one currency the store prices and charges in. Product prices carry
    # no currency of their own; each order records this value when it is
    # placed (Order.currency) and is only ever charged in it, whatever a
    # payment request says. Amounts are converted to the smallest unit by
    # multiplying by 100 (_decimal_to_cents in app/api/v1/orders/) and
    # prices are stored with two decimals, so only a currency with exactly
    # two decimals works: validate_store_currency refuses the others.
    STORE_CURRENCY: str = Field("USD", pattern=r"^[A-Z]{3}$")
    # Where the storefront is served: scheme, host and port, no trailing
    # slash. A Checkout Session sends the customer back here after Stripe's
    # hosted page; success_url/cancel_url from a client are accepted only
    # on this origin, and built on it when omitted (app/schemas/order.py,
    # create_checkout_session). The default is a local frontend; every deployed
    # environment requires https (check_deployment_settings).
    FRONTEND_URL: str = "http://localhost:3000"
    # How long an order may stay unpaid before the cancel_expired_unpaid_orders
    # task (app/tasks.py, every 5 minutes) cancels it and returns its stock.
    # Stock is taken when the order is placed, so until then those units
    # cannot be sold to anyone else. Long enough for a customer to finish
    # paying, including 3D Secure; a payment that completes after expiry is
    # flagged for manual review (a refund), not applied.
    UNPAID_ORDER_EXPIRE_MINUTES: int = Field(30, ge=1)
    # Lifetime of a Stripe Checkout Session (expires_at; Stripe accepts 30 min
    # to 24 h from its call, while expires_at is computed from the attempt's
    # created_at, so the minimum here is 31), unless its order expires first:
    # the session is then closed. Also how long an attempt whose answer from
    # Stripe never came, and so cannot be closed, keeps its order from
    # expiring or being cancelled by the customer.
    CHECKOUT_SESSION_EXPIRE_MINUTES: int = Field(60, ge=31, le=1440)
    # The most unpaid orders (new, payment pending or failed) one user can
    # hold at once. Each reserves stock until it is paid, cancelled or expired
    # (above), and only the checkout rate limit otherwise bounds how much a
    # single account can tie up. A further checkout is refused with 409.
    MAX_PENDING_ORDERS_PER_USER: int = Field(10, ge=1)
    # The most units of one product (all its variants together) one user can
    # hold in unpaid orders; a checkout beyond it is refused with 409. Without
    # it one order could take a product's whole stock off sale for free. Paid
    # units do not count, so a larger purchase takes several paid orders; a
    # shop that sells in bulk raises it.
    MAX_UNPAID_UNITS_PER_PRODUCT: int = Field(20, ge=1)
    # How many orders of one user may end unpaid (expired or cancelled) within
    # 24 hours; a further checkout is refused with 429. Without it the same
    # stock could be taken again as soon as it came back, for as long as one
    # liked, with two emails each time.
    MAX_LAPSED_ORDERS_PER_DAY: int = Field(10, ge=1)
    # How long a payment attempt whose outcome is not known yet (talking to
    # the provider, in 3D Secure, an open Checkout Session) keeps another
    # attempt for the same order from starting (409). Long enough for 3D
    # Secure; short enough that an attempt left behind by a crashed request,
    # or a Checkout Session the customer walked away from, does not keep
    # the order from being paid.
    PAYMENT_ATTEMPT_STALE_AFTER_MINUTES: int = Field(5, ge=1)
    # How many /pay attempts of one user may fail within 24 hours; a further
    # one is refused with 429. Without it one account could try 10 stolen
    # cards a minute (RATE_LIMIT_CHECKOUT), on one order or on many. A customer
    # with a mistyped or empty card needs a few tries, a card tester needs
    # hundreds. The hosted Checkout page is not counted: Stripe limits it.
    MAX_FAILED_PAYMENTS_PER_DAY: int = Field(10, ge=1)
    # How long a call to api.stripe.com may take before it is given up as
    # "outcome unknown" (PaymentProviderTimeoutError, 503): seconds to open
    # the connection, and seconds to wait for the response. The Stripe SDK's
    # own default is 80 s per try, and each call runs in a worker thread, so
    # a hung Stripe held threads (about 4 minutes with the SDK's retries)
    # until the pool was used up. STRIPE_MAX_NETWORK_RETRIES is how many
    # times the SDK repeats a call that failed on the network (same
    # idempotency key, so safe). The theoretical bound per call is
    # (connect + read) x (retries + 1) plus the SDK's backoff: 76.5 s with
    # these defaults, reached only by a Stripe that completes every TLS
    # handshake and then sends nothing for the whole read timeout. In the
    # 2026-11 chaos run (Stripe delayed past the read timeout, or dropping
    # everything) the TLS handshake of each new connection was what hung, and
    # it counts against the connect timeout: calls failed after about 16 s
    # (3 tries x 5 s plus backoff), or about 31 s when the first try reused a
    # kept-alive connection (one read timeout plus two connect timeouts).
    STRIPE_CONNECT_TIMEOUT_SECONDS: float = Field(5.0, gt=0)
    STRIPE_READ_TIMEOUT_SECONDS: float = Field(20.0, gt=0)
    STRIPE_MAX_NETWORK_RETRIES: int = Field(2, ge=0)
    # Stripe events are stored by the webhook route and applied by the
    # process_stripe_event Celery task (app/services/stripe_events.py). An
    # event that could not be applied (an error, or it overtook its payment
    # attempt) is retried after STRIPE_EVENT_RETRY_BASE_SECONDS, doubling
    # each time up to STRIPE_EVENT_RETRY_MAX_SECONDS (kept below the broker's
    # visibility_timeout, 1 hour, which re-delivers a longer-delayed task),
    # at most STRIPE_EVENT_MAX_RETRIES times; then it is "failed" and waits
    # for an admin's replay.
    STRIPE_EVENT_MAX_RETRIES: int = Field(10, ge=0)
    STRIPE_EVENT_RETRY_BASE_SECONDS: int = Field(30, ge=1)
    STRIPE_EVENT_RETRY_MAX_SECONDS: int = Field(900, ge=1, le=3000)
    # The sweeper (every minute) enqueues the events still "received" or
    # "retrying" that have not changed for this long - their task message was
    # lost (worker killed, broker restarted). Longer than
    # STRIPE_EVENT_RETRY_MAX_SECONDS, so it never races a retry still
    # waiting for its backoff. An event the route could not publish at all
    # (broker down) is marked and enqueued on the next run instead
    # (stripe_events.mark_not_enqueued). At most STRIPE_EVENT_SWEEP_BATCH
    # per run.
    STRIPE_EVENT_SWEEP_AFTER_MINUTES: int = Field(20, ge=1)
    STRIPE_EVENT_SWEEP_BATCH: int = Field(200, ge=1)

    # Daily reconciliation of our payments against the provider's
    # (app/services/reconciliation.py). It looks at payments created in the
    # last RECONCILIATION_WINDOW_DAYS days, except those younger than
    # RECONCILIATION_MIN_AGE_MINUTES (an attempt still being paid or
    # confirmed by webhook is not a difference yet). At most
    # RECONCILIATION_MAX_PAYMENTS are checked per run (those checked longest
    # ago first, so above the cap the rest come round on later runs), two
    # provider calls each, so a run stays inside the Celery time limit and
    # the provider's rate limit; the run stops early after
    # RECONCILIATION_MAX_CONSECUTIVE_ERRORS provider failures in a row
    # (the provider is down or rate limiting us; the next run tries again).
    RECONCILIATION_WINDOW_DAYS: int = Field(7, ge=1)
    RECONCILIATION_MIN_AGE_MINUTES: int = Field(60, ge=0)
    RECONCILIATION_MAX_PAYMENTS: int = Field(200, ge=1)
    RECONCILIATION_MAX_CONSECUTIVE_ERRORS: int = Field(5, ge=1)

    @field_validator("TRUSTED_PROXIES")
    @classmethod
    def validate_trusted_proxies(cls, v: list[str]) -> list[str]:
        for entry in v:
            try:
                network = ipaddress.ip_network(entry, strict=False)
            except ValueError:
                raise ValueError(
                    f"TRUSTED_PROXIES entry {entry!r} is not an IP address or a network in CIDR form"
                ) from None
            # Every client would be a proxy whose X-Forwarded-For is believed:
            # a new identity, and fresh rate limits, with each request.
            if network.prefixlen == 0:
                raise ValueError(f"TRUSTED_PROXIES entry {entry!r} trusts every address; name the proxy")
        return v

    @field_validator("FRONTEND_URL")
    @classmethod
    def validate_frontend_url(cls, v: str) -> str:
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
            raise ValueError("FRONTEND_URL must be an http(s) URL with a host")
        return v.rstrip("/")

    # In every environment, not only in a deployment: with JPY a 1000 yen
    # order was sent to the provider as 100000 (yen, Stripe's smallest JPY
    # unit), with KWD as a tenth of its price. Nothing in between notices.
    @field_validator("STORE_CURRENCY")
    @classmethod
    def validate_store_currency(cls, v: str) -> str:
        # Shaped like a currency is not enough: "ABC" matches the pattern
        # and the application would start, then Stripe would refuse every
        # payment in it.
        if v not in STRIPE_PRESENTMENT_CURRENCIES:
            raise ValueError(
                f"STORE_CURRENCY {v} is not a currency Stripe accepts for payments "
                "(https://docs.stripe.com/currencies)"
            )
        if v in WHOLE_UNITS_ONLY_CURRENCIES:
            raise ValueError(
                f"STORE_CURRENCY {v} can only be charged in whole units; prices "
                "here have two decimal places, so it is not supported"
            )
        if v in ZERO_DECIMAL_CURRENCIES or v in THREE_DECIMAL_CURRENCIES:
            decimals = "no" if v in ZERO_DECIMAL_CURRENCIES else "three"
            raise ValueError(
                f"STORE_CURRENCY {v} has {decimals} decimals; only currencies with two "
                "decimal places are supported (amounts are charged in hundredths)"
            )
        return v

    @model_validator(mode="after")
    def check_event_sweep_waits_for_retries(self) -> "Settings":
        if self.STRIPE_EVENT_SWEEP_AFTER_MINUTES * 60 <= self.STRIPE_EVENT_RETRY_MAX_SECONDS:
            raise ValueError(
                "STRIPE_EVENT_SWEEP_AFTER_MINUTES must be longer than "
                "STRIPE_EVENT_RETRY_MAX_SECONDS, or the sweeper enqueues events "
                "still waiting for their retry"
            )
        return self

    @model_validator(mode="after")
    def check_deployment_settings(self) -> "Settings":
        # Anything but development and test is a deployment, including a
        # misspelt name: failing closed costs a restart, failing open a
        # forgeable token or orders "paid" without money. Every problem is
        # reported at once, by setting name only: the message ends up in
        # logs, the values must not.
        if self.ENVIRONMENT in _UNDEPLOYED_ENVIRONMENTS:
            return self
        problems = []
        if self.LOG_LEVEL == "DEBUG":
            problems.append("LOG_LEVEL must not be DEBUG outside development and test")
        # Tests lower the cost to 4 for speed; a deployment with that cost would
        # store password hashes that are cheap to brute-force.
        if self.BCRYPT_ROUNDS < _BCRYPT_MIN_ROUNDS_DEPLOYED:
            problems.append(
                f"BCRYPT_ROUNDS must be at least {_BCRYPT_MIN_ROUNDS_DEPLOYED} outside development and test"
            )
        # The mock provider marks every order paid without taking any money.
        if self.PAYMENT_PROVIDER != "stripe":
            problems.append("PAYMENT_PROVIDER must be 'stripe' outside development and test")
        # The logging provider drops every email, including verification and
        # password-reset links, while reporting success.
        if self.EMAIL_PROVIDER != "smtp":
            problems.append("EMAIL_PROVIDER must be 'smtp' outside development and test")
        # Unverified STARTTLS hands SMTP_PASSWORD and every reset link to
        # whoever sits between the app and the mail server.
        if not self.SMTP_TLS_VERIFY:
            problems.append("SMTP_TLS_VERIFY must be true outside development and test")
        for name, minimum_bytes in (
            ("JWT_SECRET_KEY", _JWT_KEY_MIN_BYTES.get(self.JWT_ALGORITHM, 32)),
            ("STRIPE_SECRET_KEY", 0),
            ("STRIPE_WEBHOOK_SECRET", 32),
            ("POSTGRES_PASSWORD", 16),
            ("REDIS_PASSWORD", 16),
            # Issued by the mail provider, so no length of our choosing.
            ("SMTP_PASSWORD", 0),
        ):
            secret = getattr(self, name)
            value = secret.get_secret_value() if secret is not None else ""
            if not value:
                problems.append(f"{name} is not set")
            elif _looks_like_placeholder(value):
                problems.append(f"{name} is a placeholder, not a secret")
            elif len(value.encode("utf-8")) < minimum_bytes:
                problems.append(f"{name} is shorter than {minimum_bytes} bytes")
        # Paying customers are sent back here from Stripe Checkout, and the
        # links in verification and password-reset emails open it.
        if not self.FRONTEND_URL.startswith("https://"):
            problems.append("FRONTEND_URL must be an https:// URL")
        if problems:
            raise ValueError(
                f"ENVIRONMENT={self.ENVIRONMENT!r} is not deployable: " + "; ".join(problems)
            )
        # A warning, not a problem above: a demo deployment runs with them.
        unchanged = [
            name for name in _STORE_DETAIL_SETTINGS
            if getattr(self, name) == type(self).model_fields[name].default
        ]
        if unchanged:
            logger.warning(
                "Still the built-in placeholder, shown in the legal documents or used for alerts: %s",
                ", ".join(unchanged),
            )
        return self

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=".env",
        # docker-compose.yml's api service loads the whole .env file via
        # env_file, which also contains docker-compose-only variables
        # (DOCKER_POSTGRES_PORT, DOCKER_REDIS_PORT, DOCKER_NETWORK_NAME -
        # used for host port mapping/network naming, not read by the app).
        # pydantic-settings' BaseSettings defaults to forbidding unknown
        # fields, so those leaked straight through as a startup-crashing
        # ValidationError. Confirmed by actually deploying the Docker
        # image, not just running the local test suite (which sets only
        # the exact env vars Settings expects and so never exercised this
        # path)
        extra="ignore",
        # A validation error otherwise ends with a repr of the whole input,
        # secrets included, and is printed at startup into the logs.
        hide_input_in_errors=True,
    )

settings = Settings()
