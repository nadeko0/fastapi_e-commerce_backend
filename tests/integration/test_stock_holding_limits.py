"""
How much stock one customer can keep off sale without paying: a number of
units per product, for as long as an order lives, a number of times a day.
"""
from datetime import timedelta

import pytest
from payment_support import PAY_3DS, Shop, order_state, reset_provider

from app import tasks
from app.core.config import settings
from app.core.errors import ProblemType
from app.models.order import Order
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import CheckoutSessionStatus, PaymentIntentStatus

LIMIT = 20
STALE = settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES


@pytest.fixture
def shop(client, db_session, tasks_db, monkeypatch):
    for name in (
        "app.api.v1.orders.create.send_order_received_email",
        "app.services.payment.order_state.send_payment_received_email",
        "app.api.v1.orders.manage.send_order_cancellation_email",
        "app.tasks.send_order_cancellation_email",
    ):
        monkeypatch.setattr(name, lambda *a, **k: True)
    reset_provider()
    yield Shop(client, db_session)
    reset_provider()


def _age(shop, order_id, minutes):
    for row in (*shop.payments(order_id), shop.db.get(Order, order_id)):
        row.created_at -= timedelta(minutes=minutes)
    shop.db.commit()


# -- Units of one product ------------------------------------------------------


def test_one_order_cannot_take_more_units_than_the_limit(shop):
    product, buyer = shop.product(stock=500), shop.buyer()
    assert shop.add_to_cart(buyer, product, LIMIT + 1).status_code == 200

    refused = shop.place_order(buyer)

    assert refused.status_code == 409
    assert f"At most {LIMIT} units of product {product.id}" in refused.json()["detail"]
    assert shop.stock(product) == 500


def test_units_add_up_over_variants_and_unpaid_orders_until_paid(shop):
    product, other, buyer = shop.product(stock=500), shop.product(stock=500), shop.buyer()
    red, blue = (shop.variant(product, stock=500) for _ in range(2))
    assert shop.add_to_cart(buyer, product, LIMIT - 5, variant=red).status_code == 200
    first = shop.place_order(buyer).json()
    assert shop.add_to_cart(buyer, product, 3, variant=red).status_code == 200
    assert shop.add_to_cart(buyer, product, 3, variant=blue).status_code == 200
    assert shop.place_order(buyer).status_code == 409  # 15 held + 6

    # Another product and another customer have their own count.
    someone_else = shop.buyer()
    assert shop.add_to_cart(someone_else, product, LIMIT, variant=red).status_code == 200
    assert shop.place_order(someone_else).status_code == 201
    assert shop.pay(buyer, first["id"]).status_code == 200
    assert shop.add_to_cart(buyer, other, LIMIT).status_code == 200
    assert shop.place_order(buyer).status_code == 201


# -- Orders that ended unpaid ---------------------------------------------------


def test_orders_that_ended_unpaid_are_limited_per_day(shop, monkeypatch):
    monkeypatch.setattr(settings, "MAX_LAPSED_ORDERS_PER_DAY", 2)
    product, buyer = shop.product(stock=5), shop.buyer()
    expired, cancelled = (shop.order_of(buyer, product)["id"] for _ in range(2))
    assert shop.expire_unpaid(expired) == 1
    assert shop.cancel(buyer, cancelled).status_code == 200
    assert shop.add_to_cart(buyer, product).status_code == 200

    refused = shop.place_order(buyer)

    assert refused.status_code == 429
    assert refused.json()["type"] == ProblemType.RATE_LIMITED
    assert 84000 < int(refused.headers["Retry-After"]) <= 86400
    assert shop.stock(product) == 5
    _age(shop, expired, 24 * 60)
    assert shop.place_order(buyer).status_code == 201


def test_a_paid_order_an_admin_cancelled_does_not_count(shop, monkeypatch):
    monkeypatch.setattr(settings, "MAX_LAPSED_ORDERS_PER_DAY", 1)
    product, buyer = shop.product(stock=5), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    assert shop.pay(buyer, order_id).status_code == 200
    assert shop.set_status(shop.admin(), order_id, "cancelled").status_code == 200
    assert shop.add_to_cart(buyer, product).status_code == 200

    assert shop.place_order(buyer).status_code == 201


# -- An attempt does not extend the hold ----------------------------------------


def test_a_session_opened_late_does_not_extend_the_hold(shop):
    product, buyer = shop.product(stock=1), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    _age(shop, order_id, settings.UNPAID_ORDER_EXPIRE_MINUTES - 1)
    assert shop.checkout_session(buyer, order_id).status_code == 200
    _age(shop, order_id, STALE - 1)
    assert tasks.cancel_expired_unpaid_orders() == 0  # the customer may be typing the card
    _age(shop, order_id, 2)

    assert tasks.cancel_expired_unpaid_orders() == 1

    (session,) = StripePaymentProvider._sessions_by_id.values()
    assert session.status == CheckoutSessionStatus.EXPIRED
    assert shop.stock(product) == 1


def test_an_unfinished_3ds_step_does_not_extend_the_hold(shop):
    product, buyer = shop.product(stock=1), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    assert shop.pay(buyer, order_id, token=PAY_3DS).status_code == 200
    _age(shop, order_id, settings.UNPAID_ORDER_EXPIRE_MINUTES + 1)

    assert tasks.cancel_expired_unpaid_orders() == 1

    (intent,) = StripePaymentProvider._intents_by_id.values()
    assert intent.status == PaymentIntentStatus.CANCELED


def test_an_order_whose_session_was_paid_waits_for_the_webhook(shop):
    product, buyer = shop.product(stock=1), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    assert shop.checkout_session(buyer, order_id).status_code == 200
    (session,) = StripePaymentProvider._sessions_by_id.values()
    session.status, session.payment_status = CheckoutSessionStatus.COMPLETE, "paid"
    _age(shop, order_id, settings.UNPAID_ORDER_EXPIRE_MINUTES + 1)

    assert tasks.cancel_expired_unpaid_orders() == 0

    assert order_state(shop, order_id) == ("new", "pending")
    assert shop.stock(product) == 0
