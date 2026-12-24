"""
An attempt that is over, or whose order is given up, cannot be paid any more.

A declined PaymentIntent goes back to requires_payment_method at Stripe and
takes another card from whoever holds its client_secret, so it is cancelled;
and a customer's cancel closes the order's open attempts at the provider
before it gives the stock back.
"""
from datetime import timedelta

import pytest
from payment_support import (
    PAY_3DS,
    PAY_DECLINED,
    Shop,
    intent_object,
    lose_pay_answers,
    order_state,
    payment_rows,
    reset_provider,
)

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.main import app
from app.models.order import Order
from app.services.payment import get_payment_provider
from app.services.payment.exceptions import PaymentProviderTimeoutError
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import CheckoutSessionStatus, PaymentIntentStatus

KEY = "close-attempt-key"
STALE = timedelta(minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1)
LIVE_WINDOW = timedelta(minutes=settings.CHECKOUT_SESSION_EXPIRE_MINUTES + 1)


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def shop(client, db_session, tasks_db, monkeypatch):
    for name in (
        "app.services.payment.order_state.send_payment_received_email",
        "app.api.v1.orders.manage.send_order_cancellation_email",
        "app.tasks.send_order_cancellation_email",
    ):
        monkeypatch.setattr(name, lambda *a, **k: True)
    return Shop(client, db_session)


def _unreachable(self, *args, **kwargs):
    raise PaymentProviderTimeoutError("connect timeout")


def _placed(shop):
    product = shop.product(stock=1)
    buyer = shop.buyer()
    return product, buyer, shop.order_of(buyer, product)["id"]


def _the_intent():
    (intent,) = StripePaymentProvider._intents_by_id.values()
    return intent


def _the_session():
    (session,) = StripePaymentProvider._sessions_by_id.values()
    return session


def _age_attempts(shop, order_id, by):
    for payment in shop.payments(order_id):
        payment.created_at -= by
    shop.db.commit()


# -- Declined attempts ---------------------------------------------------------


def test_a_declined_payment_intent_is_cancelled_and_its_secret_not_given_out(shop):
    _product, buyer, order_id = _placed(shop)
    assert shop.pay(buyer, order_id, token=PAY_DECLINED, key=KEY).status_code == 422

    assert _the_intent().status == PaymentIntentStatus.CANCELED
    replay = shop.pay(buyer, order_id, token=PAY_DECLINED, key=KEY)
    assert (replay.json()["status"], replay.json()["client_secret"]) == ("failed", None)
    # The customer pays with another card in a new attempt.
    assert shop.pay(buyer, order_id).json()["status"] == "paid"


def test_an_intent_left_unpaid_without_an_error_is_cancelled_too(shop, monkeypatch):
    _product, buyer, order_id = _placed(shop)
    real = StripePaymentProvider.create_payment_intent

    def _not_paid(self, **kwargs):
        intent = real(self, **{**kwargs, "payment_method": PAY_3DS})
        intent.status = PaymentIntentStatus.REQUIRES_PAYMENT_METHOD
        return intent

    monkeypatch.setattr(StripePaymentProvider, "create_payment_intent", _not_paid)

    assert shop.pay(buyer, order_id).status_code == 422
    assert _the_intent().status == PaymentIntentStatus.CANCELED


def test_a_failed_3ds_step_reported_by_the_webhook_cancels_the_intent(shop):
    _product, buyer, order_id = _placed(shop)
    assert shop.pay(buyer, order_id, token=PAY_3DS).status_code == 200
    intent = _the_intent()
    intent.status = PaymentIntentStatus.REQUIRES_PAYMENT_METHOD

    shop.webhook("payment_intent.payment_failed", intent_object(intent))

    assert intent.status == PaymentIntentStatus.CANCELED
    shop.webhook("payment_intent.canceled", intent_object(intent))
    (payment,) = shop.payments(order_id)
    assert (payment.status, payment.client_secret) == ("failed", None)


def _expire(shop, buyer, order_id):
    shop.db.get(Order, order_id).created_at = utc_now() - timedelta(
        minutes=settings.UNPAID_ORDER_EXPIRE_MINUTES + 1)
    shop.db.commit()
    assert tasks.cancel_expired_unpaid_orders() == 1


def _customer_cancel(shop, buyer, order_id):
    assert shop.cancel(buyer, order_id).status_code == 200


@pytest.mark.parametrize("end_the_order", [_expire, _customer_cancel])
def test_a_declined_intent_stripe_did_not_cancel_is_closed_with_the_order(
    shop, monkeypatch, end_the_order
):
    _product, buyer, order_id = _placed(shop)
    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, "cancel_payment_intent", _unreachable)
        assert shop.pay(buyer, order_id, token=PAY_DECLINED).status_code == 422
    assert _the_intent().status == PaymentIntentStatus.REQUIRES_PAYMENT_METHOD

    end_the_order(shop, buyer, order_id)

    assert _the_intent().status == PaymentIntentStatus.CANCELED
    assert order_state(shop, order_id) == ("cancelled", "failed")


# -- The customer's cancel -----------------------------------------------------


def test_a_customer_can_give_up_an_open_checkout_session(shop):
    product, buyer, order_id = _placed(shop)
    assert shop.checkout_session(buyer, order_id).status_code == 200

    cancelled = shop.cancel(buyer, order_id)

    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert _the_session().status == CheckoutSessionStatus.EXPIRED
    assert shop.stock(product) == 1


@pytest.mark.parametrize("by_admin", [False, True], ids=["customer", "admin"])
def test_a_cancel_closes_the_attempts_at_the_injected_provider(shop, monkeypatch, by_admin):
    closed = []

    class Injected(StripePaymentProvider):
        def expire_checkout_session(self, session_id):
            closed.append(session_id)
            return super().expire_checkout_session(session_id)

    _, buyer, order_id = _placed(shop)
    assert shop.checkout_session(buyer, order_id).status_code == 200
    monkeypatch.setitem(app.dependency_overrides, get_payment_provider, Injected)

    if by_admin:
        cancelled = shop.set_status(shop.admin(), order_id, "cancelled")
    else:
        cancelled = shop.cancel(buyer, order_id)

    assert cancelled.status_code == 200, cancelled.text
    assert closed == [_the_session().id]


@pytest.mark.parametrize("age", [timedelta(0), LIVE_WINDOW], ids=["fresh", "old"])
def test_an_order_whose_session_was_paid_is_not_cancelled(shop, age):
    product, buyer, order_id = _placed(shop)
    assert shop.checkout_session(buyer, order_id).status_code == 200
    session = _the_session()
    session.status, session.payment_status = CheckoutSessionStatus.COMPLETE, "paid"
    _age_attempts(shop, order_id, age)

    refused = shop.cancel(buyer, order_id)

    assert (refused.status_code, refused.headers["Retry-After"]) == (409, "60")
    assert shop.stock(product) == 0
    # The late webhook pays the order as usual.
    (payment,) = shop.payments(order_id)
    shop.session_event("checkout.session.completed", payment, payment_intent="pi_late")
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]


def test_a_3ds_step_blocks_the_cancel_only_while_it_is_recent(shop):
    _product, buyer, order_id = _placed(shop)
    assert shop.pay(buyer, order_id, token=PAY_3DS).status_code == 200
    assert shop.cancel(buyer, order_id).status_code == 409
    _age_attempts(shop, order_id, STALE)

    assert shop.cancel(buyer, order_id).status_code == 200
    assert _the_intent().status == PaymentIntentStatus.CANCELED


def test_an_attempt_without_an_answer_blocks_the_cancel_longer(shop, monkeypatch):
    _product, buyer, order_id = _placed(shop)
    with monkeypatch.context() as patched:
        lose_pay_answers(patched)
        assert shop.pay(buyer, order_id).status_code == 503
    _age_attempts(shop, order_id, STALE)
    assert shop.cancel(buyer, order_id).status_code == 409  # it may have been charged

    _age_attempts(shop, order_id, LIVE_WINDOW)
    assert shop.cancel(buyer, order_id).status_code == 200


@pytest.mark.parametrize("meanwhile,state", [
    ("paid", ("confirmed", "paid")), ("another attempt", ("new", "pending"))])
def test_a_cancel_overtaken_while_the_provider_is_asked_changes_nothing(
    shop, monkeypatch, meanwhile, state
):
    product, buyer, order_id = _placed(shop)
    assert shop.checkout_session(buyer, order_id).status_code == 200
    _age_attempts(shop, order_id, STALE)
    (payment,) = shop.payments(order_id)
    real = StripePaymentProvider.expire_checkout_session

    def _something_happens(self, session_id):
        monkeypatch.setattr(StripePaymentProvider, "expire_checkout_session", real)
        if meanwhile == "paid":
            shop.session_event("checkout.session.completed", payment, payment_intent="pi_now")
        else:
            assert shop.pay(buyer, order_id, token=PAY_3DS).status_code == 200
        return real(self, session_id) if meanwhile == "paid" else None

    monkeypatch.setattr(StripePaymentProvider, "expire_checkout_session", _something_happens)

    assert shop.cancel(buyer, order_id).status_code == 409
    assert order_state(shop, order_id) == state
    assert shop.stock(product) == 0
