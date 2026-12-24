"""
What is said about money and stock after a refund or a cancellation: a repeated
request gets the first answer, a charge that did not pay the order is not
"paid", goods on their way are not in stock, and money kept for a cancelled
order is reported until it is returned.
"""
from datetime import timedelta

import pytest
from payment_support import Shop, new_key, order_state, reset_provider

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.core.errors import ProblemType
from app.models.payment_discrepancy import KIND_CANCELLED_NOT_REFUNDED
from app.models.payment_ledger import PaymentDispute, RefundAttempt
from app.services.payment.exceptions import PaymentProviderTimeoutError
from app.services.payment.stripe_provider import StripePaymentProvider

ADMIN = f"{settings.API_V1_STR}/admin"


@pytest.fixture
def shop(client, db_session, tasks_db, monkeypatch):
    for name in (
        "app.api.v1.orders.create.send_order_received_email",
        "app.api.v1.orders.manage.send_order_status_update_email",
        "app.services.payment.order_state.send_payment_received_email",
    ):
        monkeypatch.setattr(name, lambda *a, **k: True)
    reset_provider()
    yield Shop(client, db_session)
    reset_provider()


def _paid(shop, price="10.00", stock=5):
    product, buyer = shop.product(price=price, stock=stock), shop.buyer()
    order_id = shop.order_of(buyer, product)["id"]
    assert shop.pay(buyer, order_id).status_code == 200
    return order_id, product


# -- A repeated refund -----------------------------------------------------------


def test_a_repeated_full_refund_gets_the_first_answer(shop):
    order_id, _ = _paid(shop)
    admin, key = shop.admin(), new_key()
    first = shop.refund(admin, order_id, key=key)
    assert first.status_code == 200

    again = shop.refund(admin, order_id, key=key)

    assert (again.status_code, again.json()) == (200, first.json())
    # Another key is another refund, which a refunded order does not take.
    assert shop.refund(admin, order_id).status_code == 409


def test_a_partial_refund_repeated_after_stripe_forgot_the_key_is_not_made_twice(shop):
    order_id, _ = _paid(shop)
    admin, key = shop.admin(), new_key()
    first = shop.refund(admin, order_id, amount="4.00", key=key)
    assert first.status_code == 200
    StripePaymentProvider._refunds_by_key.clear()
    shop.db.query(RefundAttempt).update({RefundAttempt.created_at: utc_now() - timedelta(days=2)})
    shop.db.commit()

    again = shop.refund(admin, order_id, amount="4.00", key=key)

    assert (again.status_code, again.json()["id"]) == (200, first.json()["id"])
    assert len(StripePaymentProvider._refunds_by_id) == 1


def test_the_key_of_a_refund_is_not_good_for_another_amount(shop):
    order_id, _ = _paid(shop)
    admin, key = shop.admin(), new_key()
    assert shop.refund(admin, order_id, key=key).status_code == 200

    other = shop.refund(admin, order_id, amount="4.00", key=key)

    assert other.status_code == 409
    assert other.json()["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE


def test_the_key_of_a_refund_without_an_answer_is_not_good_for_another_amount(shop, monkeypatch):
    order_id, _ = _paid(shop)
    admin, key = shop.admin(), new_key()

    def lost(self, **kwargs):
        raise PaymentProviderTimeoutError()

    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, "create_refund", lost)
        assert shop.refund(admin, order_id, key=key).status_code == 503

    other = shop.refund(admin, order_id, amount="4.00", key=key)

    assert other.status_code == 409
    assert other.json()["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE
    assert StripePaymentProvider._refunds_by_id == {}


# -- A charge that did not pay the order --------------------------------------------


def test_the_key_of_a_flagged_charge_is_not_answered_as_paid(shop, monkeypatch):
    buyer, admin = shop.buyer(), shop.admin()
    order_id = shop.order_of(buyer, shop.product())["id"]
    real = StripePaymentProvider.create_payment_intent

    def cancelled_meanwhile(self, **kwargs):
        assert shop.set_status(admin, order_id, "cancelled").status_code == 200
        return real(self, **kwargs)

    monkeypatch.setattr(StripePaymentProvider, "create_payment_intent", cancelled_meanwhile)
    key = new_key()
    first = shop.pay(buyer, order_id, key=key)
    assert first.status_code == 409

    again = shop.pay(buyer, order_id, key=key)

    assert (again.status_code, again.json()["detail"]) == (409, first.json()["detail"])


def test_the_key_of_a_flagged_session_is_not_answered_as_paid(shop):
    buyer, key = shop.buyer(), new_key()
    order_id = shop.order_of(buyer, shop.product())["id"]
    assert shop.checkout_session(buyer, order_id, key=key).status_code == 200
    (attempt,) = shop.payments(order_id)
    attempt.status, attempt.requires_manual_review = "succeeded", True
    shop.db.commit()

    again = shop.checkout_session(buyer, order_id, key=key)

    assert again.status_code == 409
    assert "flagged for a refund" in again.json()["detail"]


# -- Goods on their way ---------------------------------------------------------------


def test_cancelling_a_sent_order_leaves_the_stock_alone(shop):
    order_id, product = _paid(shop, stock=5)
    admin = shop.admin()
    for status in ("processing", "sent", "cancelled"):
        assert shop.set_status(admin, order_id, status).status_code == 200

    assert shop.stock(product) == 4


# -- Money kept for a cancelled order ---------------------------------------------------


def _reported(shop, order_id=None):
    tasks.check_payment_reconciliation(order_id)
    found = shop.client.get(f"{ADMIN}/reconciliation/discrepancies", headers=shop.admin()).json()
    return [(d["kind"], d["ours"]) for d in found["items"]]


def test_a_cancelled_paid_order_is_reported_until_its_money_is_returned(shop):
    order_id, _ = _paid(shop)
    admin = shop.admin()
    assert _reported(shop, order_id) == []
    assert shop.set_status(admin, order_id, "cancelled").status_code == 200

    assert _reported(shop, order_id) == [(KIND_CANCELLED_NOT_REFUNDED, "1000")]
    assert shop.refund(admin, order_id, amount="4.00").status_code == 200
    assert _reported(shop, order_id) == [(KIND_CANCELLED_NOT_REFUNDED, "600")]

    # Also after the payment has left the window of the daily run.
    (payment,) = shop.payments(order_id)
    payment.created_at -= timedelta(days=settings.RECONCILIATION_WINDOW_DAYS + 1)
    shop.db.commit()
    assert shop.refund(admin, order_id).status_code == 200
    assert _reported(shop) == []


def test_money_a_lost_dispute_took_is_not_owed(shop):
    order_id, _ = _paid(shop)
    assert shop.set_status(shop.admin(), order_id, "cancelled").status_code == 200
    (payment,) = shop.payments(order_id)
    shop.db.add(PaymentDispute(
        payment_id=payment.id, dispute_id="du_1", amount=1000, currency=payment.currency,
        status="lost", reason="general",
    ))
    shop.db.commit()

    assert _reported(shop, order_id) == []


# -- Revenue ----------------------------------------------------------------------------


def test_revenue_leaves_out_what_was_returned(shop):
    refunded, _ = _paid(shop, price="100.00")
    disputed, _ = _paid(shop, price="50.00")
    admin = shop.admin()
    assert shop.refund(admin, refunded, amount="90.00").status_code == 200
    (payment,) = shop.payments(disputed)
    shop.db.add(PaymentDispute(
        payment_id=payment.id, dispute_id="du_2", amount=2000, currency=payment.currency,
        status="lost", reason="general",
    ))
    shop.db.commit()

    stats = shop.client.get(f"{ADMIN}/stats", params={"period": "24h"}, headers=admin).json()

    assert order_state(shop, refunded) == ("confirmed", "paid")
    assert (stats["order_count"], stats["total_revenue"]) == (2, "40.00")
    assert stats["average_order_value"] == "75.00"
