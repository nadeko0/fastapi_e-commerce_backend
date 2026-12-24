"""
One payment attempt of an order can be paid at a time.

An attempt blocks another key for PAYMENT_ATTEMPT_STALE_AFTER_MINUTES from
when it was last sent to the provider, so also while an old one is retried;
after that the new attempt first closes the old one at the provider, and
nothing is charged when that cannot be done.
"""
from datetime import timedelta

import pytest
from payment_support import PAY_3DS, Shop, order_state, payment_rows, reset_provider

from app.core.config import settings
from app.services.payment.exceptions import PaymentProviderTimeoutError
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import CheckoutSessionStatus, PaymentIntentStatus

KEY_A, KEY_B = "attempt-key-a", "attempt-key-b"


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def shop(client, db_session, monkeypatch):
    monkeypatch.setattr(
        "app.services.payment.order_state.send_payment_received_email", lambda *a, **k: True)
    return Shop(client, db_session)


def _age_attempts(shop, order_id):
    """Every attempt was last sent longer ago than it blocks another one."""
    for payment in shop.payments(order_id):
        payment.created_at -= timedelta(minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1)
    shop.db.commit()


def _unreachable(self, *args, **kwargs):
    raise PaymentProviderTimeoutError("connect timeout")


def _charges():
    return [i for i in StripePaymentProvider._intents_by_id.values()
            if i.status == PaymentIntentStatus.SUCCEEDED]


def _open_session(shop, buyer, order_id):
    """A Checkout Session the customer opened a while ago and left open."""
    response = shop.checkout_session(buyer, order_id, key=KEY_A)
    assert response.status_code == 200, response.text
    _age_attempts(shop, order_id)
    return StripePaymentProvider._sessions_by_id[response.json()["checkout_session_id"]]


@pytest.mark.parametrize("flow", ["pay", "checkout_session"])
def test_an_old_attempt_blocks_other_requests_while_it_is_retried(shop, monkeypatch, flow):
    method = {"pay": "create_payment_intent", "checkout_session": "create_checkout_session"}[flow]
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    send = getattr(shop, flow)
    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, method, _unreachable)
        assert send(buyer, order["id"], key=KEY_A).status_code == 503
    _age_attempts(shop, order["id"])
    real = getattr(StripePaymentProvider, method)
    meanwhile = []

    def _others_arrive_during_the_call(self, **kwargs):
        if not meanwhile:
            meanwhile.append(None)  # the nested requests must not nest again
            meanwhile[:] = [shop.pay(buyer, order["id"], key=KEY_B), send(buyer, order["id"], key=KEY_A)]
        return real(self, **kwargs)

    monkeypatch.setattr(StripePaymentProvider, method, _others_arrive_during_the_call)

    assert send(buyer, order["id"], key=KEY_A).status_code == 200

    assert [r.status_code for r in meanwhile] == [409, 409]
    assert "Another payment attempt" in meanwhile[0].json()["detail"]
    assert len(shop.payments(order["id"])) == 1
    assert len(_charges()) == (1 if flow == "pay" else 0)


@pytest.mark.parametrize("flow,method", [
    ("pay", "create_payment_intent"), ("checkout_session", "create_checkout_session")])
def test_an_open_session_is_expired_before_the_new_attempt_is_sent(shop, monkeypatch, flow, method):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    session = _open_session(shop, buyer, order["id"])
    real = getattr(StripePaymentProvider, method)
    seen = []

    def _look_at_the_session(self, **kwargs):
        seen.append(session.status)
        return real(self, **kwargs)

    monkeypatch.setattr(StripePaymentProvider, method, _look_at_the_session)

    assert getattr(shop, flow)(buyer, order["id"], key=KEY_B).status_code == 200
    assert seen == [CheckoutSessionStatus.EXPIRED]


def test_an_abandoned_3ds_attempt_is_cancelled_before_the_new_attempt_is_sent(shop):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    first = shop.pay(buyer, order["id"], token=PAY_3DS, key=KEY_A).json()
    _age_attempts(shop, order["id"])

    assert shop.pay(buyer, order["id"], key=KEY_B).status_code == 200
    intent = StripePaymentProvider._intents_by_id[first["transaction_id"]]
    assert intent.status == PaymentIntentStatus.CANCELED


def test_nothing_is_charged_when_the_earlier_session_was_paid(shop):
    # The customer paid on the hosted page and the webhook is late.
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    session = _open_session(shop, buyer, order["id"])
    session.status, session.payment_status = CheckoutSessionStatus.COMPLETE, "paid"

    refused = shop.pay(buyer, order["id"], key=KEY_B)

    assert refused.status_code == 409, refused.text
    assert refused.headers["Retry-After"] == "5"
    assert _charges() == []
    # The refused attempt left nothing behind; the late webhook pays the order.
    (payment,) = shop.payments(order["id"])
    shop.session_event("checkout.session.completed", payment, payment_intent="pi_late")
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 0, "USD", False)]


def test_a_refused_attempt_can_be_repeated_with_its_key(shop, monkeypatch):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    _open_session(shop, buyer, order["id"])
    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, "expire_checkout_session", _unreachable)
        assert shop.pay(buyer, order["id"], key=KEY_B).status_code == 409

    paid = shop.pay(buyer, order["id"], key=KEY_B)

    assert (paid.status_code, paid.json()["status"]) == (200, "paid")
    assert len(_charges()) == 1


def test_a_retried_attempt_stays_unknown_when_another_one_cannot_be_closed(shop, monkeypatch):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, "create_payment_intent", _unreachable)
        assert shop.pay(buyer, order["id"], key=KEY_A).status_code == 503
    _age_attempts(shop, order["id"])
    assert shop.checkout_session(buyer, order["id"], key=KEY_B).status_code == 200
    _age_attempts(shop, order["id"])

    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, "expire_checkout_session", _unreachable)
        assert shop.pay(buyer, order["id"], key=KEY_A).status_code == 409

    assert [p.status for p in shop.payments(order["id"])] == ["unknown", "processing"]
    assert _charges() == []
