"""Rate limiting, all of it, in one file.

What it is for: fairness and abuse. One caller must not crowd out the rest,
walk the catalog at machine speed, or guess passwords. Protecting the server
from load as such is a different job, done by the cap on requests in flight
(app/core/overload.py), which needs no Redis.

How it works, top to bottom:

1. LIMITS. Each API operation (method + route template) has a limit written
   the usual way, "300/minute". A handful of routes are named in
   _ROUTE_LIMITS; every other route gets RATE_LIMIT_DEFAULT.
2. WHO. A request with a valid access token is counted per user id, any
   other request per client address (client_address() below, which knows
   about reverse proxies). Auth routes are always counted per address.
3. COUNTING. A fixed window: one Redis counter per (operation, caller) that
   expires when its window ends. Checking and counting are one small Lua
   script, so one atomic round trip per request, whatever the load on a key.
4. OVER THE LIMIT: 429 with Retry-After = seconds until the window ends.
   Every counted response, 4xx and 429 included, also carries
   RateLimit-Policy and RateLimit (IETF httpapi ratelimit-headers draft),
   built from the counter and TTL the script returned and put on the
   response by RateLimitFieldsMiddleware.

Wired in once, in app/main.py, as an application-wide FastAPI dependency
(`rate_limit`). A dependency rather than a middleware because it runs after
routing: FastAPI has already matched the route, so its template is simply
`request.scope["route"].path` and /products/1 and /products/2 are one
operation with one budget. Requests that match no route never get here and
are not counted; neither are the docs and OpenAPI pages, which FastAPI
serves without dependencies.

Known trade-offs, chosen for simplicity:
- A fixed window lets a caller spend one window's budget at its very end
  and the next one's right after, so up to 2 x N in a short span. Smoothing
  that is a job for the proxy in front (nginx limit_req), not for more code
  here.
- If Redis cannot be reached the request is let through (fail open): a
  limiter that cannot count must not take the shop down with it. Two counts
  fail closed instead, with a 503 until they can count again: failed logins
  (section 5) and mail per recipient (section 6).

Why this and not a library, and what real services publish:
docs/reports/research.md, "What was implemented".
"""

import hashlib
import ipaddress
import logging
import math
import re
from functools import lru_cache
from typing import NamedTuple

import jwt
from fastapi import Request
from redis.exceptions import RedisError
from starlette.datastructures import MutableHeaders
from starlette.status import HTTP_429_TOO_MANY_REQUESTS, HTTP_503_SERVICE_UNAVAILABLE
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.audit import audit
from app.core.config import RATE_LIMIT_PATTERN, settings
from app.core.errors import Problem, ProblemType
from app.core.probes import PROBE_PATHS
from app.core.security import ACCESS_TOKEN_REQUIRED_CLAIMS, decode_token, user_id_from_subject
from app.schemas.user import canonical_email
from app.services.redis_async import get_async_redis

logger = logging.getLogger(__name__)


# --- 1. Limits ------------------------------------------------------------

# (method, route template) -> the setting holding its limit. Templates are
# as the routers declare them, without the /api/v1 they are mounted under.
# A route that is not listed gets RATE_LIMIT_DEFAULT; nothing has to be
# registered here for a new route to be limited.
_ROUTE_LIMITS = {
    ("GET", "/products/search"): "RATE_LIMIT_SEARCH",
    ("POST", "/users/register"): "RATE_LIMIT_AUTH",
    ("POST", "/users/login"): "RATE_LIMIT_AUTH",
    ("POST", "/users/me/password"): "RATE_LIMIT_AUTH",
    ("POST", "/users/password/reset"): "RATE_LIMIT_AUTH",
    ("POST", "/users/password/reset/confirm"): "RATE_LIMIT_AUTH",
    ("POST", "/users/verify-email"): "RATE_LIMIT_AUTH",
    ("POST", "/users/password/reset-token/validate"): "RATE_LIMIT_AUTH",
    ("POST", "/users/verify-email/resend"): "RATE_LIMIT_AUTH",
    # Checks the account password (deletion) and sends mail (export).
    ("POST", "/legal/data-request"): "RATE_LIMIT_AUTH",
    ("POST", "/orders"): "RATE_LIMIT_CHECKOUT",
    ("POST", "/orders/{order_id}/pay"): "RATE_LIMIT_CHECKOUT",
    ("POST", "/orders/{order_id}/checkout-session"): "RATE_LIMIT_CHECKOUT",
}

# Never limited. The webhook is authenticated by Stripe's signature and
# arrives in bursts from a few addresses; a health probe answered 429 would
# get the container restarted. The probes answer HEAD too (app/core/probes.py).
_EXEMPT = frozenset(
    {("POST", "/orders/webhooks/stripe")}
    | {(method, path) for method in ("GET", "HEAD") for path in PROBE_PATHS}
)

_UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}


class Rate(NamedTuple):
    count: int  # type: ignore[assignment]  # namedtuple field overrides tuple.count method
    seconds: int  # ...per window of this length


@lru_cache(maxsize=64)
def parse_rate(text: str) -> Rate:
    """"300/minute" -> Rate(300, 60); "10/15 minutes" -> Rate(10, 900).
    The settings are checked against the same pattern at startup."""
    match = re.fullmatch(RATE_LIMIT_PATTERN, text)
    if match is None:
        raise ValueError(f"not a rate limit: {text!r} (expected e.g. '300/minute')")
    count, multiple, unit = match.groups()
    return Rate(int(count), int(multiple or 1) * _UNIT_SECONDS[unit])


# --- 2. Who is calling ----------------------------------------------------

def _ip(text: str):
    """The address in `text` as an ipaddress object; None if it is not one."""
    try:
        address = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    # "::ffff:1.2.3.4" is how a dual-stack socket reports the IPv4 client.
    return getattr(address, "ipv4_mapped", None) or address


@lru_cache(maxsize=8)
def _trusted_networks(
    entries: tuple[str, ...],
) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks = []
    for entry in entries:
        try:
            # strict=False: "10.0.0.5/8" means the network it lies in.
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning("TRUSTED_PROXIES entry %r is not an address or network; ignored", entry)
    return tuple(networks)


def client_address(request: Request) -> str:
    """The address of the client, for use as a counter key. Never raises.

    Behind a reverse proxy the socket peer is the proxy, and the client is
    only known from X-Forwarded-For - a header anyone can send. So it is
    believed only when the peer is one of settings.TRUSTED_PROXIES, and it
    is read from the right: each proxy appends the address it received the
    request from, so the first entry from the right that is not one of our
    proxies is the client as our outermost proxy saw it. Everything to the
    left of that is whatever the client chose to write.
    """
    peer = request.client.host if request.client else "unknown"
    client = _ip(peer)
    if client is None:
        return peer  # a unix socket path, or the test client's name
    trusted = _trusted_networks(tuple(settings.TRUSTED_PROXIES))

    def is_proxy(address) -> bool:
        return any(address in network for network in trusted)

    if is_proxy(client):
        hops = [
            hop
            for value in request.headers.getlist("x-forwarded-for")
            for hop in value.split(",")
        ]
        for hop in reversed(hops):
            address = _ip(hop)
            if address is None:
                break  # garbage: nothing at or left of it can be believed
            client = address
            if not is_proxy(address):
                break
    if client.version == 6:
        # One subscriber normally holds a whole /64 and can use any address
        # in it, so IPv6 callers are counted per /64, not per address.
        return str(ipaddress.ip_network((client, 64), strict=False))
    return str(client)


def user_id_from_token(request: Request) -> str | None:
    """The user id of a valid access token on this request, or None.

    Signature, expiry and token type only - no blacklist, no database. This
    only chooses which counter the request is charged to; whether it is
    allowed is still decided by the route's own authentication. A token
    that verifies was issued by this application to that user, which is all
    a counter key needs.
    """
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        payload = decode_token(
            token.strip(),
            options={"require": ACCESS_TOKEN_REQUIRED_CLAIMS},
        )
    except jwt.PyJWTError:  # malformed, expired, or signed with another key
        return None
    if payload.get("type") != "access":
        return None
    # Only a subject that names a user (see user_id_from_subject): a token
    # whose subject names nobody authenticates nobody, so it must not open a
    # per-user counter either. The address pays for it.
    user_id = user_id_from_subject(payload.get("sub"))
    return None if user_id is None else str(user_id)


# --- 3. Counting ----------------------------------------------------------

# Count one request against KEYS[1], whose window lasts ARGV[1] milliseconds,
# and return {requests in this window including this one, ms until it ends}.
# The window starts with the first request and the key expires with it, so
# there is nothing to clean up and no clock but Redis's own. A script,
# because INCR and PEXPIRE must not be separable: a key that got its INCR
# but never its expiry would count, and block, forever.
_COUNT_LUA = """
-- Redis keeps a key alive AT its expiry instant (PTTL 0); the window is over.
if redis.call('PTTL', KEYS[1]) == 0 then
    redis.call('DEL', KEYS[1])
end
local count = redis.call('INCR', KEYS[1])
local ttl = redis.call('PTTL', KEYS[1])
if ttl < 0 then
    redis.call('PEXPIRE', KEYS[1], ARGV[1])
    ttl = tonumber(ARGV[1])
end
return {count, ttl}
"""

# redis-py's Script object: calls the script by its SHA (EVALSHA) and, when
# the server does not know it yet (first call, Redis restarted), loads it
# and calls again. Made on first use because that needs a client, and the
# client belongs to the running event loop (app/services/redis_async.py);
# every call then names the client it runs on.
_count_script = None


async def _hit(key: str, rate: Rate) -> tuple[int, int]:
    """Count one request against `key`: (requests in this window including
    this one, ms until the window ends). Raises RedisError when Redis
    cannot be asked; what that means is the caller's decision."""
    global _count_script
    redis = get_async_redis()
    if _count_script is None:
        _count_script = redis.register_script(_COUNT_LUA)  # sends nothing yet
    count, ttl_ms = await _count_script(
        keys=[key], args=[rate.seconds * 1000], client=redis
    )
    return int(count), int(ttl_ms)


def _wait(count: int, ttl_ms: int, rate: Rate) -> int:
    """0 if `count` is within `rate`, otherwise the whole seconds until the
    window ends."""
    if count <= rate.count:
        return 0
    return max(1, math.ceil(ttl_ms / 1000))


async def _count(key: str, rate: Rate) -> int:
    """Count one request against `key`. 0 if it is within `rate`, otherwise
    the whole seconds until the window ends. Raises RedisError."""
    count, ttl_ms = await _hit(key, rate)
    return _wait(count, ttl_ms, rate)


def rate_limit_headers(name: str, rate: Rate, count: int, ttl_ms: int) -> dict[str, str]:
    """RateLimit-Policy and RateLimit fields, from the state the counting
    script just returned (no extra round trip). IETF draft-ietf-httpapi-
    ratelimit-headers-11: both are Structured Field Lists whose items are
    the policy name (a String); q = quota, w = window seconds, r = remaining
    quota, t = seconds until the quota is replenished (the window's end)."""
    remaining = max(0, rate.count - count)
    reset = max(0, math.ceil(ttl_ms / 1000))
    return {
        "RateLimit-Policy": f'"{name}";q={rate.count};w={rate.seconds}',
        "RateLimit": f'"{name}";r={remaining};t={reset}',
    }


async def seconds_until_allowed(key: str, rate: Rate) -> int:
    """_count, failing open: 0 as well if Redis cannot be asked."""
    try:
        return await _count(key, rate)
    except RedisError as e:
        # Connection refused, timeout, no free connection in the pool. This
        # except must only ever wrap the Redis call: the 429 is raised by
        # the callers, outside it. (An earlier version raised it inside an
        # `except Exception` and so swallowed its own rejections.)
        logger.error("Rate limiting error, request allowed: %s", e)
        return 0


def too_many_requests(message: str, retry_after: int) -> Problem:
    return Problem(
        HTTP_429_TOO_MANY_REQUESTS,
        type=ProblemType.RATE_LIMITED,
        detail=message,
        retry_after=retry_after,
    )


def _audit_exceeded(operation: tuple[str, str], limit: str) -> None:
    """One WARNING on app.audit per refusal: the operation (method and route
    template, never the raw URL) and the limit that applied, nothing about
    the caller."""
    audit(
        "rate_limit.exceeded",
        level=logging.WARNING,
        operation=f"{operation[0]} {operation[1]}",
        limit=limit,
    )


# --- 4. The per-request check ---------------------------------------------

class RateLimiter:
    """Holds no state. A class only so that the check has one patchable
    name: the load-test tracer wraps RateLimiter.check_rate_limit."""

    async def check_rate_limit(self, request: Request) -> None:
        """Return if the request may proceed; raise the 429 if not. Either
        way the RateLimit fields go on the response (RateLimitFieldsMiddleware)."""
        if not settings.RATE_LIMIT_ENABLED:
            return
        route = request.scope.get("route")
        if route is None:
            return
        operation = (request.method, route.path)
        if operation in _EXEMPT:
            return
        # A listing with search_query runs the same ILIKE as /products/search:
        # it shares that limit and that count, or it would be the way round it.
        if operation == ("GET", "/products") and request.query_params.get("search_query"):
            operation = ("GET", "/products/search")

        setting = _ROUTE_LIMITS.get(operation, "RATE_LIMIT_DEFAULT")
        user_id = None if setting == "RATE_LIMIT_AUTH" else user_id_from_token(request)
        caller = f"user:{user_id}" if user_id else f"ip:{client_address(request)}"

        rate = parse_rate(getattr(settings, setting))
        try:
            count, ttl_ms = await _hit(f"rl:{operation[0]} {operation[1]}:{caller}", rate)
        except RedisError as e:
            # Fail open, and say nothing about a state that is not known.
            logger.error("Rate limiting error, request allowed: %s", e)
            return
        request.state.rate_limit_fields = rate_limit_headers(
            setting.removeprefix("RATE_LIMIT_").lower(), rate, count, ttl_ms
        )
        retry_after = _wait(count, ttl_ms, rate)
        if retry_after:
            _audit_exceeded(operation, getattr(settings, setting))
            raise too_many_requests("Rate limit exceeded", retry_after)


limiter = RateLimiter()


async def check_consent_change(user_id: int) -> None:
    """Count one consent change of this user; raise the 429 when the user
    has used up RATE_LIMIT_CONSENT. Called by the routes that can change
    consent, so that they share one count and /users/me is counted only
    when the value actually changes. Fails open like the other limits."""
    if not settings.RATE_LIMIT_ENABLED:
        return
    retry_after = await seconds_until_allowed(
        f"rl:consent:{user_id}", parse_rate(settings.RATE_LIMIT_CONSENT)
    )
    if retry_after:
        raise too_many_requests("Too many consent changes", retry_after)


async def rate_limit(request: Request) -> None:
    """The FastAPI dependency: FastAPI(dependencies=[Depends(rate_limit)])."""
    await limiter.check_rate_limit(request)


class RateLimitFieldsMiddleware:
    """Puts the RateLimit-Policy and RateLimit fields of a counted request on
    its response, whatever produced it: the route, a 4xx from an
    HTTPException or the validation handler, the 429. FastAPI merges headers
    a dependency sets on its Response only into a response the route
    returns, so 404, 422, 401, 409 ... went out without them. A field the
    response already has is kept: the failed-login 429 names its own
    policy. The 500 of an unhandled exception is written outside the
    middleware stack and has none.

    Plain ASGI. The fields travel in the scope's state (check_rate_limit
    writes request.state): one dict, made by RequestContextMiddleware further
    out, so every copy of the scope below shares it."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_fields(message: Message) -> None:
            if message["type"] == "http.response.start":
                fields = scope.get("state", {}).get("rate_limit_fields")
                if fields:
                    headers = MutableHeaders(scope=message)
                    for name, value in fields.items():
                        if name not in headers:
                            headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_fields)


# --- 5. Failed logins, per account ----------------------------------------
#
# RATE_LIMIT_AUTH caps what one address can try on the auth routes, whatever
# emails it names. Login attempts that were not followed by a success are
# also counted per account, twice:
#
# - per (email, client address): RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_
#   ADDRESS ("10/15 minutes"). The hard lock. It stops a guesser at its own
#   address and nobody else: the owner, logging in from anywhere else, is
#   not affected by it.
# - per email, from anywhere: RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL
#   ("100/hour"). The backstop against guessing spread over many addresses,
#   which the first count would give fresh guesses at every address.
#
# Either one used up, login for that email answers 429 until its window
# ends. The per-email count used to be the only one, at 10 per 15 minutes:
# anybody who knew an email could keep its owner out for as long as they
# liked, from one address, by failing on purpose (a completed password
# reset cleared it, and ten more requests set it again). Now one address
# can hold an account's login closed for nobody but itself, and closing it
# for the owner takes failures from many addresses, well past what one
# address may send.
#
# An attacker with enough addresses can still use the backstop up, over and
# over. It therefore does not apply to an address this account was opened
# from (a login or a completed password reset) within
# REFRESH_SESSION_MAX_DAYS: the owner at home or at work is not shut out, and
# a guesser there still has the hard lock. What is left: the owner on an
# address never used before has to wait, or to complete a password reset,
# which makes that address a known one. Sessions already open keep working.
#
# An attempt is counted when it starts and a successful login deletes the
# counts, so what stays counted is the failures - and a volley of guesses
# sent at the same instant cannot all slip past a check made before any of
# them was counted. An attempt refused by the per-address count is not
# counted against the email: otherwise one address hammering away after
# its own lock would run the email's count up and lock everybody out after
# all. The counts are for the canonical form of the email submitted, whether
# or not an account exists, and nothing here looks at the database, so the answer
# cannot be used to find out which emails are registered.

def _email_digest(email: str) -> str:
    # The same function the account lookup uses, so that every spelling that
    # reaches an account is charged to its one count. A digest, so that no
    # mailbox sits in a key name.
    canonical = canonical_email(email).encode("utf-8", "replace")
    return hashlib.sha256(canonical).hexdigest()[:32]


class _LoginKeys(NamedTuple):
    pair: str  # failures of this email from this address
    email: str  # failures of this email from anywhere
    known: str  # set while the account was opened from this address lately


def _login_keys(email: str, request: Request) -> _LoginKeys:
    digest, address = _email_digest(email), client_address(request)
    return _LoginKeys(
        pair=f"rl:login-failures:{digest}:{address}",
        email=f"rl:login-failures:{digest}",
        known=f"rl:login-known:{digest}:{address}",
    )


# How long a client is told to wait when the count cannot be kept. A Redis
# outage is rarely over in a second (the 1 of the in-flight cap's 503 in
# app/core/overload.py), and a client retrying every second would only add
# to the load of a recovering service.
LOGIN_UNAVAILABLE_RETRY_AFTER = 30


def login_unavailable() -> Problem:
    """The 503 of a login that cannot be completed because Redis does not
    answer: the failed-attempt count cannot be kept (check_login_attempt), or
    the refresh token cannot be recorded (the route's issue_refresh_token)."""
    return Problem(
        HTTP_503_SERVICE_UNAVAILABLE,
        detail="Login is temporarily unavailable",
        retry_after=LOGIN_UNAVAILABLE_RETRY_AFTER,
    )


async def check_login_attempt(email: str, request: Request) -> None:
    """Call before the password is looked at; raises the 429 when this
    email has used up its failed attempts, from this address or from
    everywhere. Two Redis round trips, a third once the count from everywhere
    is used up; no database.

    Unlike every other limit here this one fails closed: if Redis cannot be
    asked, the attempt is refused with a 503. Failing open would give a
    password guesser unlimited attempts for exactly as long as Redis is
    down - or can be made to look down, by loading it. 503 and not 429:
    the client did nothing wrong and nothing is counted against it; the
    service cannot decide right now, and Retry-After says when to ask
    again. Sessions already open are not affected."""
    if not settings.RATE_LIMIT_ENABLED:
        return
    keys = _login_keys(email, request)
    try:
        setting = "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS"
        rate = parse_rate(getattr(settings, setting))
        count, ttl_ms = await _hit(keys.pair, rate)
        if not _wait(count, ttl_ms, rate):
            setting = "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL"
            rate = parse_rate(getattr(settings, setting))
            count, ttl_ms = await _hit(keys.email, rate)
            if _wait(count, ttl_ms, rate) and await get_async_redis().exists(keys.known):
                return
    except RedisError as e:
        logger.error("Rate limiting error, login refused: %s", e)
        raise login_unavailable() from e
    retry_after = _wait(count, ttl_ms, rate)
    if retry_after:
        route = request.scope.get("route")
        operation = (request.method, route.path if route is not None else request.url.path)
        _audit_exceeded(operation, getattr(settings, setting))
        error = too_many_requests("Too many failed login attempts", retry_after)
        # The policy that refused it, not the route's (RateLimitFieldsMiddleware
        # keeps fields the response already has).
        error.headers = {
            **(error.headers or {}),
            **rate_limit_headers(setting.removeprefix("RATE_LIMIT_").lower(), rate, count, ttl_ms),
        }
        raise error


async def clear_login_failures(email: str, request: Request) -> None:
    """Call after a successful login or a completed password reset: clears
    the email's count and its count at this address, and remembers the address
    as one the account is used from. Counts other addresses ran up for the
    email stay: they are somebody else's failures."""
    if not settings.RATE_LIMIT_ENABLED:
        return
    try:
        keys = _login_keys(email, request)
        async with get_async_redis().pipeline() as pipe:
            pipe.delete(keys.pair, keys.email)
            pipe.set(keys.known, "1", ex=settings.REFRESH_SESSION_MAX_DAYS * 86400)
            await pipe.execute()
    except RedisError as e:
        logger.error("Rate limiting error, failed-login count not cleared: %s", e)


# --- 6. Mail, per recipient -----------------------------------------------
#
# Registration, password reset and verification resend send mail to an address
# the caller names. RATE_LIMIT_AUTH counts the caller, so one caller could
# still send one mailbox some 40 messages a minute, at the cost of the mail
# quota and the domain's reputation. Each kind of mail has its own count:
# with one for all, asking for registrations would use up a stranger's
# password resets.

MAIL_PER_RECIPIENT = "3/15 minutes"


async def seconds_until_mail_allowed(kind: str, email: str) -> int:
    """Count one mail of this kind to this address: 0 if it may be sent,
    otherwise the seconds until one may. Call it whether or not the address has
    an account, and never tell an anonymous caller the outcome.

    Fails closed with a 503, unlike the limits on requests: an outage of Redis
    can be brought about from outside (its memory filled), and without the
    count the same caller could then send mail without any limit."""
    if not settings.RATE_LIMIT_ENABLED:
        return 0
    rate = parse_rate(MAIL_PER_RECIPIENT)
    try:
        retry_after = await _count(f"rl:mail:{kind}:{_email_digest(email)}", rate)
    except RedisError as e:
        logger.error("Rate limiting error, %s mail refused: %s", kind, e)
        raise Problem(
            HTTP_503_SERVICE_UNAVAILABLE,
            detail="Email cannot be sent right now, please retry",
            retry_after=LOGIN_UNAVAILABLE_RETRY_AFTER,
        ) from e
    if retry_after:
        _audit_exceeded(("mail", kind), MAIL_PER_RECIPIENT)
    return retry_after
