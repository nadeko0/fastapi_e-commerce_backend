"""
The error and race paths of the order/payment routes (app/api/v1/orders.py)
that the flow tests do not reach: an Idempotency-Key race lost at the
unique index, the provider timing out, refusing a reused key or rejecting
the request, Redis failing under the refund bookkeeping, and outcomes
reported twice or out of order. Each test checks what the customer is
told and what is left behind: the order's status and payment_status, the
Payment rows, stock, and the emails queued.

A race is reproduced by committing the competing row from another session
at the point the route has passed its own pre-check and not yet committed
(the suite's sessions share one SQLite connection, so the route then sees
it at its commit exactly as Postgres would show it the other transaction's
row).
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import freezegun.config
import pytest
from conftest import IS_POSTGRES, TestingSessionLocal
from freezegun import freeze_time
from payment_support import (
    CART,
    PAY_3DS,
    PAY_DECLINED,
    Outbox,
    Shop,
    cents,
    intent_object,
    new_key,
    order_state,
    payment_rows,
    reset_provider,
)
from sqlalchemy import event
from sqlalchemy.orm import Session

from app.api.v1.orders import _payments as orders_module
from app.core.clock import utc_now
from app.core.errors import ProblemType
from app.core.security import create_access_token
from app.models.order import Order
from app.models.payment import Payment
from app.models.user import User
from app.services.payment.exceptions import (
    IdempotencyError,
    InvalidRequestError,
    PaymentProviderTimeoutError,
)
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import PaymentIntentStatus
from app.services.redis_async import AsyncRedisService


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def outbox(monkeypatch):
    return Outbox(monkeypatch)


@pytest.fixture
def shop(client, db_session):
    return Shop(client, db_session)


# A twin request that inserts its row while this request holds the order's
# FOR UPDATE lock cannot exist on PostgreSQL: the insert takes a FOR KEY SHARE
# lock on the order it references (payments.order_id), which FOR UPDATE
# conflicts with, so the twin waits until this request has committed (the
# lock itself is shown in test_postgres_only.py). SQLite, which has no row
# locks, is where the twin can be simulated.
_needs_no_row_locks = pytest.mark.skipif(
    IS_POSTGRES,
    reason="the simulated twin would wait for the order row lock this request holds "
    "(an insert referencing the order conflicts with FOR UPDATE)",
)


def _insert_from_another_session(row):
    db = TestingSessionLocal()
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


def _provider_calls(monkeypatch, name):
    """Count calls to one mock-provider method, still running it."""
    calls = []
    real = getattr(StripePaymentProvider, name)

    def _counting(self, *args, **kwargs):
        calls.append(kwargs)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(StripePaymentProvider, name, _counting)
    return calls


def _provider_raises(monkeypatch, name, error):
    def _raise(self, *args, **kwargs):
        raise error

    monkeypatch.setattr(StripePaymentProvider, name, _raise)


# -- POST /orders --------------------------------------------------------------

def test_order_needs_a_phone_number_on_the_profile(shop, outbox):
    product = shop.product(stock=5)
    buyer = shop.buyer()
    user = shop.db.get(User, buyer.user_id)
    user.phone = None
    shop.db.commit()
    assert shop.add_to_cart(buyer, product, 2).status_code == 200

    response = shop.place_order(buyer)

    assert response.status_code == 400
    assert "phone" in response.json()["detail"]
    assert shop.stock(product) == 5
    assert shop.db.query(Order).count() == 0
    assert outbox.take() == []


def test_order_racing_a_twin_with_the_same_key_returns_the_twins_order(
    shop, outbox, monkeypatch
):
    # Two checkouts with one key both pass the "already placed?" read; the
    # unique index lets one insert its order. The loser rolls back and
    # answers with the winner's order. That index fails the INSERT, which
    # the flush right after db.add(order) sends - and only the commit
    # further down was guarded, so the loser answered 500.
    product = shop.product(price="7.50", stock=5)
    buyer = shop.buyer()
    assert shop.add_to_cart(buyer, product, 2).status_code == 200
    key = new_key()
    real_get_cart = AsyncRedisService.get_cart
    twin = {}

    async def _twin_commits_first(self, user_id):
        if twin:
            return await real_get_cart(self, user_id)
        twin["id"] = _insert_from_another_session(Order(
            user_id=buyer.user_id, status="new", payment_status="pending",
            shipping_address_id=buyer.address_id, idempotency_key=key,
            total_amount=Decimal("15.00"), currency="USD",
        ))
        return await real_get_cart(self, user_id)

    monkeypatch.setattr(AsyncRedisService, "get_cart", _twin_commits_first)

    response = shop.place_order(buyer, key=key)

    assert response.status_code == 201, response.text
    assert response.json()["id"] == twin["id"]
    assert [o.id for o in shop.db.query(Order).all()] == [twin["id"]]
    # The loser took no stock (the twin row was inserted directly, so it
    # took none either) and its cart lines were not removed.
    assert shop.stock(product) == 5
    cart = shop.client.get(CART, headers=buyer.headers)
    assert [i["quantity"] for i in cart.json()["items"]] == [2]
    # Only the request that placed the order confirms it.
    assert outbox.take() == []


# -- POST /orders/{id}/pay -------------------------------------------------------

def test_pay_with_an_amount_other_than_the_total_is_refused_before_the_provider(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    created = _provider_calls(monkeypatch, "create_payment_intent")

    response = shop.pay(buyer, order["id"], amount="19.98")

    assert response.status_code == 400
    assert response.json()["detail"] == "Payment amount does not match order total"
    assert created == []
    assert shop.payments(order["id"]) == []
    assert order_state(shop, order["id"]) == ("new", "pending")


@_needs_no_row_locks
def test_pay_racing_a_twin_with_the_same_key_is_told_the_twin_is_in_flight(
    shop, outbox, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    key = new_key()
    real_guard = orders_module._guard_currency_matches_order
    twin = {}

    def _twin_records_its_attempt_first(requested_currency, order_row):
        twin["id"] = _insert_from_another_session(Payment(
            order_id=order_row.id, provider="stripe", payment_intent_id="pi_twin_attempt",
            idempotency_key=key, amount=1999, currency="USD", status="processing",
        ))
        return real_guard(requested_currency, order_row)

    monkeypatch.setattr(
        "app.api.v1.orders.pay._guard_currency_matches_order", _twin_records_its_attempt_first
    )
    created = _provider_calls(monkeypatch, "create_payment_intent")

    response = shop.pay(buyer, order["id"], key=key)

    # The twin's request is still being processed (draft-ietf-httpapi-
    # idempotency-key-header, section 2.7): 409, asking to retry.
    assert response.status_code == 409, response.text
    assert response.json()["type"].endswith("/idempotency-key-in-use")
    assert response.headers["Retry-After"] == "5"
    # The loser never reached the provider: one attempt, one charge at most.
    assert created == []
    assert payment_rows(shop, order["id"]) == [("processing", 1999, 0, "USD", False)]
    assert order_state(shop, order["id"]) == ("new", "pending")
    assert outbox.take() == []


def test_pay_whose_provider_key_is_refused_as_reused_answers_409(shop, outbox, monkeypatch):
    # The provider refuses the request outright (IdempotencyError: the key
    # is already in use at the provider). Nothing was charged by this
    # request, and the order is left as it was.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    _provider_raises(monkeypatch, "create_payment_intent",
                     IdempotencyError("Keys for idempotent requests can only be used once"))

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 409
    assert "Idempotency key" in response.json()["detail"]
    assert order_state(shop, order["id"]) == ("new", "pending")
    assert [p[1:] for p in payment_rows(shop, order["id"])] == [(1999, 0, "USD", False)]
    assert outbox.take() == []


def _create_reports(monkeypatch, status):
    real_create = StripePaymentProvider.create_payment_intent

    def _create(self, **kwargs):
        assert kwargs.get("confirm") is True
        intent = real_create(self, **kwargs)
        intent.status = status
        return intent

    monkeypatch.setattr(StripePaymentProvider, "create_payment_intent", _create)


def test_pay_whose_intent_is_still_processing_is_not_marked_paid(shop, outbox, monkeypatch):
    # The live provider reports any PaymentIntent status it does not model
    # (requires_capture, ...) and Stripe's own "processing" as PROCESSING.
    # /pay treated everything that was not requires_action as a success:
    # the order was marked paid, confirmed and emailed before any money
    # was taken. The outcome of a processing intent arrives by webhook.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    _create_reports(monkeypatch, PaymentIntentStatus.PROCESSING)

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "pending"
    assert order_state(shop, order["id"]) == ("new", "pending")
    assert payment_rows(shop, order["id"]) == [("processing", 1999, 0, "USD", False)]
    assert outbox.take() == []
    # The webhook then settles it.
    payment = shop.payments(order["id"])[0]
    assert shop.intent_event("payment_intent.succeeded", payment).status_code == 200
    assert order_state(shop, order["id"]) == ("confirmed", "paid")


@pytest.mark.parametrize("status", [
    PaymentIntentStatus.REQUIRES_PAYMENT_METHOD,
    PaymentIntentStatus.CANCELED,
    PaymentIntentStatus.REQUIRES_CONFIRMATION,
])
def test_pay_whose_intent_ends_unpaid_without_an_error_fails_the_attempt(
    shop, outbox, monkeypatch, status
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    _create_reports(monkeypatch, status)

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 422, response.text
    assert order_state(shop, order["id"]) == ("new", "failed")
    assert payment_rows(shop, order["id"]) == [("failed", 1999, 0, "USD", False)]
    assert outbox.take() == []


# -- POST /orders/{id}/checkout-session ----------------------------------------

@_needs_no_row_locks
def test_checkout_session_racing_a_twin_with_the_same_key_returns_the_twins_session(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    real_guard = orders_module._guard_currency_matches_order
    twin = {}

    def _twin_records_its_session_first(requested_currency, order_row):
        twin["id"] = _insert_from_another_session(Payment(
            order_id=order_row.id, provider="stripe", payment_intent_id="pending-twin",
            idempotency_key=key, amount=1999, currency="USD", status="processing",
            checkout_session_id="cs_test_twin", checkout_session_url="https://pay.test/twin",
        ))
        return real_guard(requested_currency, order_row)

    monkeypatch.setattr(
        "app.api.v1.orders.checkout._guard_currency_matches_order", _twin_records_its_session_first
    )
    created = _provider_calls(monkeypatch, "create_checkout_session")

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["payment_id"], body["checkout_session_id"], body["url"]) == (
        twin["id"], "cs_test_twin", "https://pay.test/twin")
    assert created == []
    assert len(shop.payments(order["id"])) == 1


def test_checkout_session_provider_timeout_leaves_the_attempt_unknown(shop, outbox, monkeypatch):
    product = shop.product(price="19.99", stock=3)
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    _provider_raises(monkeypatch, "create_checkout_session", PaymentProviderTimeoutError())

    response = shop.checkout_session(buyer, order["id"])

    assert response.status_code == 503
    assert response.headers["Retry-After"]
    assert response.json()["detail"] == "Payment provider unavailable, please retry"
    assert payment_rows(shop, order["id"]) == [("unknown", 1999, 0, "USD", False)]
    assert shop.payments(order["id"])[0].checkout_session_id is None
    assert order_state(shop, order["id"]) == ("new", "pending")
    assert shop.stock(product) == 2
    assert outbox.take() == []


def test_checkout_session_after_a_timeout_with_a_new_key_answers_409_and_creates_nothing(
    shop, monkeypatch
):
    # The first request may have created its session at Stripe: a new key
    # would be a second session for the order. Only the first key settles it.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_checkout_session", PaymentProviderTimeoutError())
        assert shop.checkout_session(buyer, order["id"]).status_code == 503
    created = _provider_calls(monkeypatch, "create_checkout_session")

    response = shop.checkout_session(buyer, order["id"])

    assert response.status_code == 409
    assert "same Idempotency-Key" in response.json()["detail"]
    assert created == []
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_checkout_session_retried_with_its_key_after_a_lost_response_reaches_the_same_session(
    shop, monkeypatch
):
    # Stripe created the session but the answer was lost. Same key -> the
    # same create request with the same Stripe idempotency key; Stripe
    # replays the original session, so there is exactly one.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _lose_the_response(patched, "create_checkout_session")
        assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]
    (lost_session,) = StripePaymentProvider._sessions_by_key.values()
    created = _provider_calls(monkeypatch, "create_checkout_session")

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 200, response.text
    assert response.json()["checkout_session_id"] == lost_session.id
    assert len(created) == 1
    assert created[0]["idempotency_key"] == f"checkout-order-{order['id']}:{key}"
    assert len(StripePaymentProvider._sessions_by_key) == 1
    row = shop.payments(order["id"])[0]
    assert (row.status, row.checkout_session_id) == ("processing", lost_session.id)
    # Settled: the same key now replays, and does not reach Stripe.
    assert shop.checkout_session(buyer, order["id"], key=key).status_code == 200
    assert len(created) == 1


def test_checkout_session_retry_that_times_out_again_stays_unknown(shop, monkeypatch):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    _provider_raises(monkeypatch, "create_checkout_session", PaymentProviderTimeoutError())
    assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503

    assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503

    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_checkout_session_retry_the_provider_rejects_fails_the_attempt(shop, monkeypatch):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_checkout_session", PaymentProviderTimeoutError())
        assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503
    _provider_raises(monkeypatch, "create_checkout_session",
                     InvalidRequestError("Invalid currency: 'usd'", param="currency"))

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 400
    assert [p.status for p in shop.payments(order["id"])] == ["failed"]


def test_checkout_session_retry_refused_by_the_provider_as_a_reused_key_leaves_it_unknown(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_checkout_session", PaymentProviderTimeoutError())
        assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503
    _provider_raises(monkeypatch, "create_checkout_session", IdempotencyError("reused"))

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert "checkout session parameters" in response.json()["detail"]
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_checkout_session_retry_of_an_unknown_attempt_whose_order_was_cancelled_answers_409(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    _provider_raises(monkeypatch, "create_checkout_session", PaymentProviderTimeoutError())
    assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503
    shop.db.query(Payment).filter(Payment.order_id == order["id"]).update({"status": "failed"})
    shop.db.commit()
    assert shop.cancel(buyer, order["id"]).status_code == 200
    shop.db.query(Payment).filter(Payment.order_id == order["id"]).update({"status": "unknown"})
    shop.db.commit()

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_checkout_session_retry_of_an_unknown_attempt_is_blocked_by_another_in_flight(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    _provider_raises(monkeypatch, "create_checkout_session", PaymentProviderTimeoutError())
    assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503
    shop.db.add(Payment(
        order_id=order["id"], provider="stripe", payment_intent_id="pi_other",
        idempotency_key=new_key(), amount=1999, currency="USD", status="processing"))
    shop.db.commit()

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert sorted(p.status for p in shop.payments(order["id"])) == ["processing", "unknown"]


def test_pay_with_the_key_of_an_unknown_checkout_attempt_answers_409_and_reaches_no_provider(
    shop, monkeypatch
):
    # The key belongs to a checkout-session attempt: /pay must not run it
    # as a PaymentIntent (a second way to charge the order).
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_checkout_session", PaymentProviderTimeoutError())
        assert shop.checkout_session(buyer, order["id"], key=key).status_code == 503
    created = _provider_calls(monkeypatch, "create_payment_intent")

    response = shop.pay(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert "checkout session" in response.json()["detail"]
    assert created == []
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_checkout_session_with_the_key_of_an_unknown_pay_attempt_answers_409(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_payment_intent", PaymentProviderTimeoutError())
        assert shop.pay(buyer, order["id"], key=key).status_code == 503
    created = _provider_calls(monkeypatch, "create_checkout_session")

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert created == []
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_checkout_session_whose_provider_key_is_refused_as_reused_answers_409(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    _provider_raises(monkeypatch, "create_checkout_session",
                     IdempotencyError("Keys for idempotent requests can only be used once"))

    response = shop.checkout_session(buyer, order["id"])

    assert response.status_code == 409
    assert "checkout session parameters" in response.json()["detail"]
    assert order_state(shop, order["id"]) == ("new", "pending")
    assert shop.payments(order["id"])[0].checkout_session_id is None


def test_checkout_session_the_provider_rejects_fails_the_attempt_with_400(shop, monkeypatch):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    _provider_raises(monkeypatch, "create_checkout_session",
                     InvalidRequestError("Invalid currency: 'usd'", param="currency"))

    response = shop.checkout_session(buyer, order["id"])

    assert response.status_code == 400
    # The provider's own wording is logged, not sent to the client.
    assert response.json()["detail"] == (
        "The checkout session could not be created: the payment details were not accepted")
    assert payment_rows(shop, order["id"]) == [("failed", 1999, 0, "USD", False)]
    # The order itself is untouched and can be paid another way.
    assert order_state(shop, order["id"]) == ("new", "pending")
    assert shop.pay(buyer, order["id"]).status_code == 200


def test_checkout_session_retried_with_the_key_of_a_failed_attempt_answers_409_not_500(
    shop, monkeypatch
):
    # The provider rejected the first request: its attempt is recorded
    # as failed, with no session. A retry with the same key found that row
    # without a session, went on to insert a second row with the same key
    # and hit the unique index - answering 500.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_checkout_session",
                         InvalidRequestError("Invalid currency: 'usd'", param="currency"))
        assert shop.checkout_session(buyer, order["id"], key=key).status_code == 400
    created = _provider_calls(monkeypatch, "create_checkout_session")

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409, response.text
    assert "new Idempotency-Key" in response.json()["detail"]
    assert created == []
    assert payment_rows(shop, order["id"]) == [("failed", 1999, 0, "USD", False)]
    # A new key goes through.
    assert shop.checkout_session(buyer, order["id"]).status_code == 200


def test_checkout_session_with_the_key_of_a_declined_pay_attempt_answers_409_not_500(shop):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    assert shop.pay(buyer, order["id"], token=PAY_DECLINED, key=key).status_code == 422

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409, response.text
    assert [p.status for p in shop.payments(order["id"])] == ["failed"]
    assert order_state(shop, order["id"]) == ("new", "failed")


@_needs_no_row_locks
def test_checkout_session_racing_a_twin_still_creating_its_session_answers_409(
    shop, monkeypatch
):
    # The twin has recorded its attempt but is still waiting on the
    # provider, so there is no session to replay yet.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    real_guard = orders_module._guard_currency_matches_order

    def _twin_records_its_attempt_first(requested_currency, order_row):
        _insert_from_another_session(Payment(
            order_id=order_row.id, provider="stripe", payment_intent_id="pending-twin",
            idempotency_key=key, amount=1999, currency="USD", status="processing",
        ))
        return real_guard(requested_currency, order_row)

    monkeypatch.setattr(
        "app.api.v1.orders.checkout._guard_currency_matches_order", _twin_records_its_attempt_first
    )
    created = _provider_calls(monkeypatch, "create_checkout_session")

    response = shop.checkout_session(buyer, order["id"], key=key)

    assert response.status_code == 409, response.text
    assert created == []
    assert len(shop.payments(order["id"])) == 1


# -- POST /orders/{id}/refund ----------------------------------------------------

def _paid_order(shop, price="19.99"):
    product = shop.product(price=price, stock=4)
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"]).status_code == 200
    return product, buyer, order


def test_refund_provider_timeout_answers_503_and_records_nothing(shop, outbox, monkeypatch):
    product, buyer, order = _paid_order(shop)
    admin = shop.admin()
    outbox.take()
    _provider_raises(monkeypatch, "create_refund", PaymentProviderTimeoutError())

    response = shop.refund(admin, order["id"], amount="5.00")

    assert response.status_code == 503
    assert response.headers["Retry-After"]
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert shop.stock(product) == 3
    assert outbox.take() == []


def test_refund_still_recorded_when_redis_cannot_guard_the_bookkeeping(
    shop, fake_redis, monkeypatch
):
    # The SETNX marker that keeps a replayed refund from being counted
    # twice fails open: the provider already took the refund, so it is
    # recorded rather than lost.
    _, _, order = _paid_order(shop)
    admin = shop.admin()
    real_set = fake_redis.set

    def _set(name, *args, **kwargs):
        if str(name).startswith("refund_applied:"):
            raise ConnectionError("Redis is down")
        return real_set(name, *args, **kwargs)

    monkeypatch.setattr(fake_redis, "set", _set)

    response = shop.refund(admin, order["id"], amount="4.99")

    assert response.status_code == 200, response.text
    body = response.json()
    assert (Decimal(body["amount"]), body["payment_status"]) == (Decimal("4.99"), "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 499, "USD", False)]


def test_a_refund_replayed_while_redis_is_down_is_counted_once(shop, fake_redis, monkeypatch):
    # The only guard against counting a replayed refund twice was a Redis
    # SETNX marker, and it failed open: with Redis down, a retried refund
    # (same Idempotency-Key, so the provider returned the same refund) was
    # added to amount_refunded a second time. Two retries of 10.00 on a
    # 19.99 charge broke the refunded <= amount constraint and answered 500.
    _, _, order = _paid_order(shop)
    admin = shop.admin()
    real_set = fake_redis.set

    def _set(name, *args, **kwargs):
        if str(name).startswith("refund_applied:"):
            raise ConnectionError("Redis is down")
        return real_set(name, *args, **kwargs)

    monkeypatch.setattr(fake_redis, "set", _set)
    key = new_key()

    first = shop.refund(admin, order["id"], amount="10.00", key=key)
    replay = shop.refund(admin, order["id"], amount="10.00", key=key)

    assert first.status_code == 200, first.text
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 1000, "USD", False)]
    assert order_state(shop, order["id"]) == ("confirmed", "paid")


# -- Outcomes reported twice or out of order -------------------------------------

def test_success_reported_again_by_webhook_after_pay_changes_nothing(shop, outbox):
    # /pay applied the success itself; Stripe then delivers
    # payment_intent.succeeded for the same intent (another event id). It
    # is acknowledged as applied, with no second email and no change.
    product, buyer, order = _paid_order(shop)
    assert [e[0] for e in outbox.take()] == ["received", "payment_received"]
    payment = shop.payments(order["id"])[0]

    response = shop.intent_event("payment_intent.succeeded", payment)

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert outbox.take() == []


def test_failure_reported_after_the_attempt_succeeded_changes_nothing(shop, outbox):
    _, _, order = _paid_order(shop)
    outbox.take()
    payment = shop.payments(order["id"])[0]

    response = shop.intent_event("payment_intent.payment_failed", payment)

    assert response.status_code == 200
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert outbox.take() == []


def test_payment_for_an_order_already_moved_on_keeps_its_status(shop, outbox):
    # Orders that an admin moved on before paying existed before the status
    # route required payment (an admin cannot do it any more); the payment
    # still marks such an order paid without moving it back to confirmed.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    shop.db.get(Order, order["id"]).status = "processing"
    shop.db.commit()
    outbox.take()

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 200, response.text
    assert order_state(shop, order["id"]) == ("processing", "paid")
    assert [(e[0], e[3], e[4]) for e in outbox.take()] == [
        ("payment_received", "processing", "paid")]


def test_checkout_completed_with_an_expanded_payment_intent_backfills_its_id(shop, outbox):
    # The session's payment_intent is a string id on webhook payloads, but
    # an expanded object ({"id": ...}) is read the same way.
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    assert shop.checkout_session(buyer, order["id"]).status_code == 200
    payment = shop.payments(order["id"])[0]

    response = shop.session_event("checkout.session.completed", payment,
                                  payment_intent={"id": "pi_expanded_object", "object": "payment_intent"})

    assert response.status_code == 200
    assert response.json()["applied"] is True
    assert shop.payments(order["id"])[0].payment_intent_id == "pi_expanded_object"
    assert order_state(shop, order["id"]) == ("confirmed", "paid")


def test_3ds_attempt_success_reported_twice_with_different_event_ids_applies_once(
    shop, outbox
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"], token=PAY_3DS).json()["requires_action"]
    outbox.take()
    payment = shop.payments(order["id"])[0]

    first = shop.intent_event("payment_intent.succeeded", payment)
    second = shop.intent_event("payment_intent.succeeded", payment)

    assert first.json()["applied"] is True
    assert second.json()["applied"] is True
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert [(e[0], e[4]) for e in outbox.take()] == [("payment_received", "paid")]
    assert cents(order["total_amount"]) == 1999


# -- /pay after a timeout: the outcome is unknown, not failed -------------------

def _lose_the_response(monkeypatch, name):
    """The provider carries out the call and the response never arrives."""
    real = getattr(StripePaymentProvider, name)

    def _lost(self, *args, **kwargs):
        real(self, *args, **kwargs)
        raise PaymentProviderTimeoutError("response lost")

    monkeypatch.setattr(StripePaymentProvider, name, _lost)


def test_pay_retried_with_its_key_after_a_lost_confirm_response_reaches_the_same_intent(
    shop, monkeypatch
):
    # Legacy pre-7.1.0 two-call attempt: create succeeded (and saved `pi_...`)
    # and confirm succeeded at Stripe, but confirm's answer was lost so the
    # attempt is `unknown`. Retrying with the same key retrieves the existing
    # PaymentIntent, sees it already succeeded, and completes without a second
    # create or confirm call.
    from app.core.config import settings
    from app.core.idempotency import request_fingerprint
    from app.services.payment.attempts import _provider_idempotency_key

    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    order_row = shop.order(order["id"])
    key = new_key()
    provider_key = _provider_idempotency_key("pay", order_row, key)
    provider = StripePaymentProvider()
    intent = provider.create_payment_intent(
        amount=1999,
        currency="USD",
        idempotency_key=provider_key,
        payment_method="pm_card_visa",
        metadata={"order_id": str(order["id"])},
    )
    provider.confirm_payment_intent(
        intent.id,
        idempotency_key=f"{provider_key}:confirm",
        return_url=f"{settings.FRONTEND_URL}/checkout/return?order_id={order['id']}",
    )
    shop.db.add(Payment(
        order_id=order["id"],
        provider="stripe",
        payment_intent_id=intent.id,
        idempotency_key=key,
        idempotency_fingerprint=request_fingerprint(
            operation="pay",
            body={
                "amount": str(order_row.total_amount),
                "currency": None,
                "payment_method_token": "pm_card_visa",
            },
        ),
        amount=1999,
        currency="USD",
        status="unknown",
        client_secret=intent.client_secret,
    ))
    shop.db.commit()
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]
    created = _provider_calls(monkeypatch, "create_payment_intent")
    confirmed = _provider_calls(monkeypatch, "confirm_payment_intent")
    retrieved = _provider_calls(monkeypatch, "retrieve_payment_intent")
    first_intent_id = intent.id

    response = shop.pay(buyer, order["id"], key=key)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "paid"
    assert response.json()["transaction_id"] == first_intent_id
    assert created == []
    assert confirmed == []
    assert len(retrieved) == 1
    assert len(StripePaymentProvider._intents_by_id) == 1
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert order_state(shop, order["id"]) == ("confirmed", "paid")


def test_pay_retried_with_its_key_after_a_lost_create_response_creates_one_intent(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _lose_the_response(patched, "create_payment_intent")
        assert shop.pay(buyer, order["id"], key=key).status_code == 503
    assert len(StripePaymentProvider._intents_by_id) == 1

    response = shop.pay(buyer, order["id"], key=key)

    assert response.status_code == 200, response.text
    assert len(StripePaymentProvider._intents_by_id) == 1
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]


def test_pay_with_a_new_key_while_an_attempt_is_unknown_answers_409_and_charges_nothing(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    with monkeypatch.context() as patched:
        _lose_the_response(patched, "create_payment_intent")
        assert shop.pay(buyer, order["id"]).status_code == 503

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 409
    assert "same Idempotency-Key" in response.json()["detail"]
    assert len(StripePaymentProvider._intents_by_id) == 1
    assert [c["confirm"] for c in StripePaymentProvider._create_calls] == [True]
    assert StripePaymentProvider._confirm_calls == []
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_pay_retry_that_times_out_again_stays_unknown(shop, monkeypatch):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    _provider_raises(monkeypatch, "create_payment_intent", PaymentProviderTimeoutError())
    assert shop.pay(buyer, order["id"], key=key).status_code == 503

    assert shop.pay(buyer, order["id"], key=key).status_code == 503

    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_pay_retry_of_an_unknown_attempt_whose_order_was_cancelled_answers_409(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    _provider_raises(monkeypatch, "create_payment_intent", PaymentProviderTimeoutError())
    assert shop.pay(buyer, order["id"], key=key).status_code == 503
    # The attempt is unknown, and the order is cancelled meanwhile.
    shop.db.query(Payment).filter(Payment.order_id == order["id"]).update({"status": "failed"})
    shop.db.commit()
    assert shop.cancel(buyer, order["id"]).status_code == 200
    shop.db.query(Payment).filter(Payment.order_id == order["id"]).update({"status": "unknown"})
    shop.db.commit()

    response = shop.pay(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_pay_retry_of_an_unknown_attempt_is_blocked_by_another_attempt_in_flight(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    _provider_raises(monkeypatch, "create_payment_intent", PaymentProviderTimeoutError())
    assert shop.pay(buyer, order["id"], key=key).status_code == 503
    # A second attempt that started after the first one went stale.
    shop.db.add(Payment(
        order_id=order["id"], provider="stripe", payment_intent_id="pi_other",
        idempotency_key=new_key(), amount=1999, currency="USD", status="processing"))
    shop.db.commit()

    response = shop.pay(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert sorted(p.status for p in shop.payments(order["id"])) == ["processing", "unknown"]


def test_pay_retry_refused_by_the_provider_as_a_reused_key_leaves_the_attempt_unknown(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_payment_intent", PaymentProviderTimeoutError())
        assert shop.pay(buyer, order["id"], key=key).status_code == 503
    _provider_raises(monkeypatch, "create_payment_intent", IdempotencyError("reused"))

    response = shop.pay(buyer, order["id"], key=key)

    assert response.status_code == 409
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]


def test_pay_and_refund_with_255_char_idempotency_key_succeed_with_mock(shop, outbox):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    admin = shop.admin()
    order = shop.order_of(buyer, product)
    pay_key = "p" * 255
    refund_key = "r" * 255

    first = shop.pay(buyer, order["id"], key=pay_key)
    replay = shop.pay(buyer, order["id"], key=pay_key)
    refund = shop.refund(admin, order["id"], key=refund_key)

    assert first.status_code == 200, first.text
    assert first.json()["status"] == "paid"
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]
    assert refund.status_code == 200, refund.text
    assert refund.json()["payment_status"] == "refunded"


def _freeze_db_clocks(monkeypatch):
    """Make freezegun control both TestClient threads and SQLAlchemy defaults."""
    monkeypatch.setattr(freezegun.config.settings, "default_ignore_list", [])

    def _stamp(session, _context, _instances):
        for obj in session.new:
            if hasattr(obj, "created_at") and obj.created_at is None:
                obj.created_at = utc_now()
            if hasattr(obj, "updated_at") and obj.updated_at is None:
                obj.updated_at = utc_now()

    event.listen(Session, "before_flush", _stamp)
    return _stamp


def test_pay_unknown_attempt_retried_at_22h_reaches_provider_and_at_24h_returns_409(
    shop, outbox, monkeypatch
):
    stamp = _freeze_db_clocks(monkeypatch)
    start = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    try:
        with freeze_time(start) as clock:
            product = shop.product(price="19.99", stock=5)
            buyer = shop.buyer()
            order_22h = shop.order_of(buyer, product)
            clock.tick()  # another cart, not the one just ordered
            order_24h = shop.order_of(buyer, product)
            key_22h = new_key()
            key_24h = new_key()

            with monkeypatch.context() as patched:
                _provider_raises(patched, "create_payment_intent", PaymentProviderTimeoutError())
                assert shop.pay(buyer, order_22h["id"], key=key_22h).status_code == 503
                assert shop.pay(buyer, order_24h["id"], key=key_24h).status_code == 503

            # At 22 hours (under the 23 h cutoff), retry still reaches the provider.
            clock.move_to(start + timedelta(hours=22))
            buyer.headers = {"Authorization": f"Bearer {create_access_token(buyer.user_id)}"}
            created_22h = _provider_calls(monkeypatch, "create_payment_intent")
            confirmed_22h = _provider_calls(monkeypatch, "confirm_payment_intent")

            resp_22h = shop.pay(buyer, order_22h["id"], key=key_22h)
            assert resp_22h.status_code == 200, resp_22h.text
            assert resp_22h.json()["status"] == "paid"
            assert len(created_22h) == 1
            assert created_22h[0]["confirm"] is True
            assert confirmed_22h == []

            # At 24 hours (past the 23 h cutoff), retry must NOT call the provider.
            clock.move_to(start + timedelta(hours=24))
            buyer.headers = {"Authorization": f"Bearer {create_access_token(buyer.user_id)}"}
            created_24h = _provider_calls(monkeypatch, "create_payment_intent")
            confirmed_24h = _provider_calls(monkeypatch, "confirm_payment_intent")

            resp_24h = shop.pay(buyer, order_24h["id"], key=key_24h)
            assert resp_24h.status_code == 409, resp_24h.text
            body = resp_24h.json()
            assert body["type"] == ProblemType.PAYMENT_ATTEMPT_UNRESOLVED
            assert body["title"] == "Payment attempt unresolved"
            assert "reconciliation" in body["detail"].lower()
            assert "Retry-After" not in resp_24h.headers
            assert "retry_after" not in body
            assert created_24h == [] and confirmed_24h == []
            assert [p.status for p in shop.payments(order_24h["id"])] == ["unknown"]
    finally:
        event.remove(Session, "before_flush", stamp)


def test_one_call_processing_attempt_retried_after_stale_window_retrieves_without_confirm(
    shop, outbox, monkeypatch
):
    from app.core.config import settings

    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    key = new_key()
    with monkeypatch.context() as patched:
        _create_reports(patched, PaymentIntentStatus.PROCESSING)
        first = shop.pay(buyer, order["id"], key=key)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "pending"
    [attempt] = shop.payments(order["id"])
    assert attempt.payment_intent_id.startswith("pi_")
    assert attempt.status == "processing"

    # While processing within the stale window, a new attempt with another key is 409.
    blocked = shop.pay(buyer, order["id"], key=new_key())
    assert blocked.status_code == 409

    # Move past PAYMENT_ATTEMPT_STALE_AFTER_MINUTES so retrying `key` triggers
    # is_stale_processing and checks the PaymentIntent state at the provider.
    attempt.created_at = utc_now() - timedelta(
        minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1
    )
    shop.db.commit()

    # Provider still reports PROCESSING: retrieve runs, NO confirm/create call.
    StripePaymentProvider._intents_by_id[attempt.payment_intent_id].status = (
        PaymentIntentStatus.PROCESSING
    )
    StripePaymentProvider._create_calls.clear()
    StripePaymentProvider._confirm_calls.clear()
    still_processing = shop.pay(buyer, order["id"], key=key)
    assert still_processing.status_code == 200, still_processing.text
    assert still_processing.json()["status"] == "pending"
    assert StripePaymentProvider._create_calls == []
    assert StripePaymentProvider._confirm_calls == []
    assert payment_rows(shop, order["id"]) == [("processing", 1999, 0, "USD", False)]
    assert order_state(shop, order["id"]) == ("new", "pending")

    # Provider now reports SUCCEEDED: retrieve settles the order, NO confirm call.
    StripePaymentProvider._intents_by_id[attempt.payment_intent_id].status = (
        PaymentIntentStatus.SUCCEEDED
    )
    settled = shop.pay(buyer, order["id"], key=key)
    assert settled.status_code == 200, settled.text
    assert settled.json()["status"] == "paid"
    assert StripePaymentProvider._create_calls == []
    assert StripePaymentProvider._confirm_calls == []
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert order_state(shop, order["id"]) == ("confirmed", "paid")


def test_one_call_processing_attempt_retried_after_stale_window_fails_when_retrieved_unpaid(
    shop, outbox, monkeypatch
):
    from app.core.config import settings

    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    outbox.take()
    key = new_key()
    with monkeypatch.context() as patched:
        _create_reports(patched, PaymentIntentStatus.PROCESSING)
        assert shop.pay(buyer, order["id"], key=key).status_code == 200
    [attempt] = shop.payments(order["id"])
    attempt.created_at = utc_now() - timedelta(
        minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1
    )
    shop.db.commit()

    StripePaymentProvider._intents_by_id[attempt.payment_intent_id].status = (
        PaymentIntentStatus.REQUIRES_PAYMENT_METHOD
    )
    StripePaymentProvider._create_calls.clear()
    StripePaymentProvider._confirm_calls.clear()
    retried = shop.pay(buyer, order["id"], key=key)

    assert retried.status_code == 422, retried.text
    assert retried.json()["type"] == ProblemType.PAYMENT_DECLINED
    assert StripePaymentProvider._create_calls == []
    assert StripePaymentProvider._confirm_calls == []
    assert payment_rows(shop, order["id"]) == [("failed", 1999, 0, "USD", False)]
    assert order_state(shop, order["id"]) == ("new", "failed")


def test_legacy_pending_row_completes_with_confirm_false_then_confirm(shop):
    from app.core.config import settings
    from app.core.idempotency import request_fingerprint
    from app.services.payment.attempts import _provider_idempotency_key

    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    order_row = shop.order(order["id"])
    key = new_key()
    provider_key = _provider_idempotency_key("pay", order_row, key)

    # Pre-7.1.0 create(confirm=False, return_url=None) succeeded at Stripe under
    # provider_key while the response was lost (DB holds plain "pending-...").
    intent = StripePaymentProvider().create_payment_intent(
        amount=1999,
        currency="USD",
        idempotency_key=provider_key,
        payment_method="pm_card_visa",
        metadata={"order_id": str(order["id"])},
    )
    shop.db.add(Payment(
        order_id=order["id"],
        provider="stripe",
        payment_intent_id="pending-legacy0001",
        idempotency_key=key,
        idempotency_fingerprint=request_fingerprint(
            operation="pay",
            body={
                "amount": str(order_row.total_amount),
                "currency": None,
                "payment_method_token": "pm_card_visa",
            },
        ),
        amount=1999,
        currency="USD",
        status="unknown",
    ))
    shop.db.commit()
    StripePaymentProvider._create_calls.clear()
    StripePaymentProvider._confirm_calls.clear()

    retried = shop.pay(buyer, order["id"], key=key)

    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "paid"
    assert retried.json()["transaction_id"] == intent.id
    assert len(StripePaymentProvider._create_calls) == 1
    assert StripePaymentProvider._create_calls[0]["confirm"] is False
    assert StripePaymentProvider._create_calls[0]["return_url"] is None
    assert len(StripePaymentProvider._confirm_calls) == 1
    assert StripePaymentProvider._confirm_calls[0]["idempotency_key"] == f"{provider_key}:confirm"
    assert StripePaymentProvider._confirm_calls[0]["return_url"] == (
        f"{settings.FRONTEND_URL}/checkout/return?order_id={order['id']}"
    )
    assert len(StripePaymentProvider._intents_by_id) == 1


def test_new_one_call_pending_row_uses_pending_1c_prefix_and_retries_with_confirm_true(
    shop, monkeypatch
):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()
    with monkeypatch.context() as patched:
        _provider_raises(patched, "create_payment_intent", PaymentProviderTimeoutError())
        assert shop.pay(buyer, order["id"], key=key).status_code == 503
    [attempt] = shop.payments(order["id"])
    assert attempt.payment_intent_id.startswith("pending-1c-")
    assert attempt.status == "unknown"

    StripePaymentProvider._create_calls.clear()
    StripePaymentProvider._confirm_calls.clear()
    retried = shop.pay(buyer, order["id"], key=key)

    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "paid"
    assert len(StripePaymentProvider._create_calls) == 1
    assert StripePaymentProvider._create_calls[0]["confirm"] is True
    assert StripePaymentProvider._confirm_calls == []


def test_pay_3ds_response_and_replay_preserve_fields_and_requires_action(shop):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()

    first = shop.pay(buyer, order["id"], token=PAY_3DS, key=key)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["status"] == "requires_action"
    assert first_body["requires_action"] is True
    assert first_body["payment_method"] == "stripe"
    assert first_body["currency"] == "USD"
    assert first_body["payment_method_token"] == PAY_3DS
    assert first_body["client_secret"]

    replay = shop.pay(buyer, order["id"], token=PAY_3DS, key=key)
    assert replay.status_code == 200, replay.text
    replay_body = replay.json()
    assert replay_body["status"] == "requires_action"
    assert replay_body["requires_action"] is True
    assert replay_body["payment_method"] == "stripe"
    assert replay_body["currency"] == "USD"
    assert replay_body["client_secret"] == first_body["client_secret"]


def test_pay_paid_response_and_replay_have_the_same_fields_and_no_client_secret(shop):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    key = new_key()

    first = shop.pay(buyer, order["id"], key=key)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert first_body["transaction_id"] in StripePaymentProvider._intents_by_id
    assert first_body["status"] == "paid"
    assert first_body["requires_action"] is False
    # Only the browser needs it, to finish a payment; this one is finished.
    assert first_body["client_secret"] is None
    [paid] = shop.payments(order["id"])
    assert (paid.status, paid.client_secret) == ("succeeded", None)

    replay = shop.pay(buyer, order["id"], key=key)
    assert replay.status_code == 200, replay.text
    replay_body = replay.json()
    assert replay_body["status"] == "paid"
    assert replay_body["requires_action"] is False
    assert replay_body["payment_method"] == "stripe"
    assert replay_body["currency"] == "USD"
    assert replay_body["client_secret"] == first_body["client_secret"]


def test_a_success_event_ahead_of_the_pay_answer_leaves_no_client_secret(shop, monkeypatch):
    # The event has paid the attempt when /pay writes down Stripe's answer,
    # the secret included.
    order = shop.order_of(buyer := shop.buyer(), shop.product(price="19.99"))
    real_create = StripePaymentProvider.create_payment_intent

    def _event_first(self, **kwargs):
        intent = real_create(self, **kwargs)
        event = shop.webhook("payment_intent.succeeded", intent_object(intent))
        assert event.json() == {"status": "processed", "applied": True}
        return intent

    monkeypatch.setattr(StripePaymentProvider, "create_payment_intent", _event_first)

    assert shop.pay(buyer, order["id"]).json()["status"] == "paid"
    [paid] = shop.payments(order["id"])
    assert (paid.status, paid.client_secret) == ("succeeded", None)


def test_pay_names_the_order_and_the_attempt_in_the_metadata(shop):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 200, response.text
    intent = StripePaymentProvider._intents_by_id[response.json()["transaction_id"]]
    assert intent.metadata == {
        "order_id": str(order["id"]), "payment_id": str(response.json()["id"])}


def test_pay_provider_idempotency_error_returns_idempotency_key_in_use_problem(shop, monkeypatch):
    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    _provider_raises(
        monkeypatch,
        "create_payment_intent",
        IdempotencyError("Keys for idempotent requests can only be used once"),
    )

    response = shop.pay(buyer, order["id"])

    assert response.status_code == 409
    assert response.json()["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE


def test_legacy_pending_row_without_cached_intent_sends_payment_method_and_stores_secret(shop):
    """Pre-7.1.0 timeout before Stripe cached the create must still pass payment_method and save client_secret."""
    from app.core.idempotency import request_fingerprint

    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    order_row = shop.order(order["id"])
    key = new_key()

    shop.db.add(Payment(
        order_id=order["id"],
        provider="stripe",
        payment_intent_id="pending-legacy0002",
        idempotency_key=key,
        idempotency_fingerprint=request_fingerprint(
            operation="pay",
            body={
                "amount": str(order_row.total_amount),
                "currency": None,
                "payment_method_token": PAY_3DS,
            },
        ),
        amount=1999,
        currency="USD",
        status="unknown",
    ))
    shop.db.commit()

    # 3D Secure: the secret of an attempt that is paid at once is not kept.
    retried = shop.pay(buyer, order["id"], token=PAY_3DS, key=key)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "requires_action"
    assert retried.json()["client_secret"]

    replay = shop.pay(buyer, order["id"], token=PAY_3DS, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["client_secret"] == retried.json()["client_secret"]


def test_legacy_unconfirmed_3ds_intent_retry_sends_return_url(shop):
    """Retrying an unconfirmed 3DS PaymentIntent must pass return_url to confirm_payment_intent."""
    from app.core.config import settings
    from app.core.idempotency import request_fingerprint
    from app.services.payment.attempts import _provider_idempotency_key

    product = shop.product(price="19.99")
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    order_row = shop.order(order["id"])
    key = new_key()
    provider_key = _provider_idempotency_key("pay", order_row, key)

    intent = StripePaymentProvider().create_payment_intent(
        amount=1999,
        currency="USD",
        idempotency_key=provider_key,
        payment_method=PAY_3DS,
        metadata={"order_id": str(order["id"])},
    )
    shop.db.add(Payment(
        order_id=order["id"],
        provider="stripe",
        payment_intent_id=intent.id,
        idempotency_key=key,
        idempotency_fingerprint=request_fingerprint(
            operation="pay",
            body={
                "amount": str(order_row.total_amount),
                "currency": None,
                "payment_method_token": PAY_3DS,
            },
        ),
        amount=1999,
        currency="USD",
        status="unknown",
        client_secret=intent.client_secret,
    ))
    shop.db.commit()

    retried = shop.pay(buyer, order["id"], token=PAY_3DS, key=key)
    assert retried.status_code == 200, retried.text
    body = retried.json()
    assert body["status"] == "requires_action"
    assert body["next_action"]["redirect_to_url"]["return_url"] == (
        f"{settings.FRONTEND_URL}/checkout/return?order_id={order['id']}"
    )
