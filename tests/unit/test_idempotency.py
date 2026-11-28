import hashlib
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.core.idempotency import order_key_header_description
from app.services.payment.attempts import (
    STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH,
    _provider_idempotency_key,
)
from app.services.payment.exceptions import InvalidRequestError
from app.services.payment.stripe_provider import StripePaymentProvider


def test_order_key_header_description_includes_ttl():
    desc = order_key_header_description()
    assert str(settings.IDEMPOTENCY_KEY_TTL_HOURS) in desc
    assert "None" not in desc


def test_provider_idempotency_key_keeps_short_key_unchanged():
    order = SimpleNamespace(id=42)
    key = _provider_idempotency_key("pay", order, "short-client-key")
    assert key == "pay-order-42:short-client-key"
    assert len(f"{key}:confirm") <= STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH


def test_provider_idempotency_key_boundary_at_255_with_confirm():
    order = SimpleNamespace(id=42)
    prefix = "pay-order-42:"
    # Largest client_key such that "{prefix}{client_key}:confirm" is 255 chars.
    max_plain_len = STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH - len(prefix) - len(":confirm")
    plain_key = "a" * max_plain_len
    too_long_key = "a" * (max_plain_len + 1)

    assert _provider_idempotency_key("pay", order, plain_key) == f"{prefix}{plain_key}"
    hashed = _provider_idempotency_key("pay", order, too_long_key)
    expected_digest = hashlib.sha256(too_long_key.encode("utf-8")).hexdigest()
    assert hashed == f"pay-order-42:sha256:{expected_digest}"
    assert len(f"{hashed}:confirm") <= STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH


def test_provider_idempotency_key_hashes_255_char_client_key_deterministically():
    order = SimpleNamespace(id=123456)
    client_key = "k" * 255
    expected_digest = hashlib.sha256(client_key.encode("utf-8")).hexdigest()

    first = _provider_idempotency_key("pay", order, client_key)
    second = _provider_idempotency_key("pay", order, client_key)

    assert first == second == f"pay-order-123456:sha256:{expected_digest}"
    assert len(f"{first}:confirm") <= STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH


def test_mock_provider_rejects_idempotency_keys_over_255_chars():
    StripePaymentProvider.reset_mock_state()
    provider = StripePaymentProvider()
    over_limit = "x" * (STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH + 1)

    with pytest.raises(InvalidRequestError):
        provider.create_payment_intent(amount=1000, currency="USD", idempotency_key=over_limit)
    with pytest.raises(InvalidRequestError):
        provider.confirm_payment_intent("pi_1", idempotency_key=over_limit, return_url="http://localhost:3000/r")
    with pytest.raises(InvalidRequestError):
        provider.create_checkout_session(
            amount=1000,
            currency="USD",
            idempotency_key=over_limit,
            success_url="http://localhost:3000/s",
            cancel_url="http://localhost:3000/c",
        )
    with pytest.raises(InvalidRequestError):
        provider.create_refund(payment_intent_id="pi_1", idempotency_key=over_limit)
