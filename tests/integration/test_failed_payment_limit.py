"""
/pay is no place to test stolen cards: a user's failed attempts are limited
per day, over all their orders, and a decline does not say what was wrong with
the card.
"""
import logging
from datetime import timedelta

import pytest
from payment_support import PAY_DECLINED, Shop, new_key, order_state, reset_provider

from app.core.config import settings
from app.core.errors import ProblemType
from app.services.payment.stripe_provider import StripePaymentProvider

LIMIT = 3


@pytest.fixture
def shop(client, db_session, monkeypatch):
    monkeypatch.setattr(settings, "MAX_FAILED_PAYMENTS_PER_DAY", LIMIT)
    for name in (
        "app.services.payment.order_state.send_payment_received_email",
        "app.api.v1.orders.manage.send_order_cancellation_email",
    ):
        monkeypatch.setattr(name, lambda *a, **k: True)
    reset_provider()
    yield Shop(client, db_session)
    reset_provider()


def _decline(shop, buyer, order_id, key=None):
    response = shop.pay(buyer, order_id, token=PAY_DECLINED, key=key)
    assert response.status_code == 422, response.text


def test_failed_payments_are_limited_over_all_orders_of_a_user(shop):
    product, buyer = shop.product(), shop.buyer()
    first, second = (shop.order_of(buyer, product)["id"] for _ in range(2))
    key = new_key()
    _decline(shop, buyer, first, key=key)
    _decline(shop, buyer, first)
    assert shop.cancel(buyer, first).status_code == 200  # a new order is no way around it
    _decline(shop, buyer, second)
    asked = len(StripePaymentProvider._intents_by_id)

    refused = shop.pay(buyer, second)

    assert refused.status_code == 429
    assert refused.json()["type"] == ProblemType.RATE_LIMITED
    assert 86000 < int(refused.headers["Retry-After"]) <= 86400
    assert len(StripePaymentProvider._intents_by_id) == asked  # not sent to Stripe
    # The key of an earlier attempt still gets its outcome; the hosted page and
    # other customers are not affected.
    assert shop.pay(buyer, first, token=PAY_DECLINED, key=key).json()["status"] == "failed"
    assert shop.checkout_session(buyer, second).status_code == 200
    other = shop.buyer()
    assert shop.pay(other, shop.order_of(other, product)["id"]).status_code == 200


def test_failed_payments_older_than_a_day_do_not_count(shop):
    product, buyer = shop.product(), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    for _ in range(LIMIT):
        _decline(shop, buyer, order_id)
    assert shop.pay(buyer, order_id).status_code == 429
    shop.payments(order_id)[0].created_at -= timedelta(days=1)
    shop.db.commit()

    assert shop.pay(buyer, order_id).status_code == 200
    assert order_state(shop, order_id) == ("confirmed", "paid")


def test_an_expired_checkout_session_is_not_a_failed_card(shop):
    product, buyer = shop.product(), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    for _ in range(LIMIT):
        assert shop.checkout_session(buyer, order_id).status_code == 200
        shop.session_event("checkout.session.expired", shop.payments(order_id)[-1])
    assert {p.status for p in shop.payments(order_id)} == {"failed"}

    assert shop.pay(buyer, order_id).status_code == 200


def test_every_decline_reads_the_same_and_its_reason_is_logged(shop, caplog):
    cards = ("pm_card_visa_chargeDeclinedInsufficientFunds", "pm_card_chargeDeclinedIncorrectCvc")
    buyer = shop.buyer()
    order_id = shop.order_of(buyer, shop.product())["id"]
    with caplog.at_level(logging.WARNING, logger="app.api.v1.orders"):
        answers = [shop.pay(buyer, order_id, token=card).json() for card in cards]

    assert {a["detail"] for a in answers} == {"Your card was declined."}
    assert {a["type"] for a in answers} == {ProblemType.PAYMENT_DECLINED}
    assert "insufficient_funds" in caplog.text
    assert "incorrect_cvc" in caplog.text
