"""
Request fingerprint for the Idempotency-Key endpoints.

draft-ietf-httpapi-idempotency-key-header-09, section 2.4: a resource may
store a fingerprint of the request payload with the key, to detect a key
reused with a different request. Section 2.7: such a request is answered
with 422.

The fingerprint is stored next to the key (orders.idempotency_fingerprint,
payments.idempotency_fingerprint). A row stored before the column existed has
none (NULL) and is replayed as before: there is nothing to compare it with.

Expiry (section 2.3: "The resource SHOULD define such expiration policy and
publish it in the documentation"): a key is honoured for
IDEMPOTENCY_KEY_TTL_HOURS from the moment its row was created. The sweep in
app.tasks clears the key and fingerprint of older ORDERS (POST /orders sends
no key to a provider), which frees the unique index; the rows stay.
The key of a payment attempt (/pay, /checkout-session) is kept on the
attempt row and never cleared from the index, so settled outcomes replay
indefinitely; however, an unresolved ("unknown") attempt is retried at the
provider only within 23 hours of creation (a margin under Stripe's
at-least-24-hour idempotency window), after which a retry is answered 409
(payment-attempt-unresolved) instead of risking a duplicate charge. Refund
attempts follow the same 23-hour rule via `refund_attempts`: each request is
recorded before calling the provider so retries reuse the first amount and
stale unresolved retries are answered 409 (payment-attempt-unresolved).
"""
import hashlib
import json
from typing import Any

from fastapi import status

from app.core.config import settings
from app.core.errors import Problem, ProblemType

# Margin under Stripe's "at least 24 hours" idempotency-key retention
# (https://docs.stripe.com/api/idempotent_requests,
# https://docs.stripe.com/error-low-level): after 24 h Stripe may prune
# the key and treat a retry as a new operation.
PROVIDER_IDEMPOTENCY_WINDOW_HOURS = 23

REUSED_KEY_DETAIL = "Idempotency-Key was already used with a different request payload"


def request_fingerprint(**parts: Any) -> str:
    """
    SHA-256 (hex) of the canonical JSON of the parts that define a request:
    keys sorted, no insignificant whitespace, ASCII only, so equal values
    always give the same bytes. Pass the validated values (a pydantic model's
    `model_dump(mode="json")`, the typed query parameters), not the raw body,
    so that 19.9 and 19.90 are one payload.
    """
    canonical = json.dumps(
        parts, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str
    )
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def ensure_same_request(stored: str | None, fingerprint: str) -> None:
    """422 when the key was first used by a different request; no-op for a
    row stored without a fingerprint."""
    if stored is not None and stored != fingerprint:
        raise Problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            type=ProblemType.IDEMPOTENCY_KEY_REUSED,
            detail=REUSED_KEY_DETAIL,
        )


# The draft makes the value a quoted Structured Field string (section 2.1). It
# is not parsed as one: clients already send bare keys, as Stripe's API takes.
_OPAQUE_KEY = " An opaque string, compared exactly as sent: quotes around it are part of the key."

ORDER_KEY_HEADER_DESCRIPTION_TEMPLATE = (
    "Unique per checkout attempt; resend the same value when retrying. A key is "
    "honoured for {hours} hours after the request that first used it; after that "
    "the same value is treated as a new key."
) + _OPAQUE_KEY

PAYMENT_KEY_HEADER_DESCRIPTION = (
    "Unique per payment attempt; resend the same value when retrying. The key is "
    "bound to the order's payment attempts so settled outcomes replay without "
    "expiring; an unresolved (unknown) attempt is retried at the provider for up "
    "to 23 hours (after that, retries return 409 payment-attempt-unresolved); a "
    "failed attempt needs a new key."
) + _OPAQUE_KEY

REFUND_KEY_HEADER_DESCRIPTION = (
    "Unique per refund; resend the same value when retrying. The request is "
    "recorded locally before calling the payment provider so retries reuse the "
    "same amount; an unresolved attempt is retried at the provider for up to "
    "23 hours (after that, retries return 409 payment-attempt-unresolved)."
) + _OPAQUE_KEY


def order_key_header_description() -> str:
    """The OpenAPI description of POST /orders' Idempotency-Key: the only key
    that expires (IDEMPOTENCY_KEY_TTL_HOURS)."""
    return ORDER_KEY_HEADER_DESCRIPTION_TEMPLATE.format(
        hours=settings.IDEMPOTENCY_KEY_TTL_HOURS
    )
