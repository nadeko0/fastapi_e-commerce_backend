"""
A refund or a lost dispute whose event is applied before the success of the
charge it returns: Stripe does not deliver events in order. The order must end
as it would have the other way round, and never go out unpaid.
"""
import pytest
from payment_support import PAY_3DS, Outbox, Shop, order_state, payment_rows, reset_provider
from stripe_event_support import run_event

from app.models.payment import WebhookEvent


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def outbox(monkeypatch):
    return Outbox(monkeypatch)


@pytest.fixture
def shop(client, db_session, outbox):
    return Shop(client, db_session)


def _refund(shop, intent_id, amount, event_id=None):
    return shop.webhook("refund.created", {
        "id": "re_early", "object": "refund", "amount": amount, "currency": "usd",
        "payment_intent": intent_id, "status": "succeeded",
    }, event_id=event_id)


def _awaiting_3ds(shop):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    assert shop.pay(buyer, order["id"], token=PAY_3DS).json()["status"] == "requires_action"
    (payment,) = shop.payments(order["id"])
    return order["id"], payment


def test_an_order_refunded_before_its_success_is_not_confirmed(shop, outbox):
    order_id, payment = _awaiting_3ds(shop)
    _refund(shop, payment.payment_intent_id, payment.amount)
    outbox.take()

    shop.intent_event("payment_intent.succeeded", payment)

    assert order_state(shop, order_id) == ("new", "refunded")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]
    assert outbox.take() == []
    admin = shop.admin()
    assert shop.set_status(admin, order_id, "confirmed").status_code == 409
    assert shop.set_status(admin, order_id, "cancelled").status_code == 200


def test_a_dispute_lost_before_the_success_counts_as_well(shop):
    order_id, payment = _awaiting_3ds(shop)
    shop.webhook("charge.dispute.closed", {
        "id": "dp_early", "object": "dispute", "amount": payment.amount, "currency": "usd",
        "payment_intent": payment.payment_intent_id, "status": "lost", "reason": "fraudulent",
    })

    shop.intent_event("payment_intent.succeeded", payment)

    assert order_state(shop, order_id) == ("new", "refunded")


def test_a_partial_refund_before_the_success_leaves_the_order_paid(shop, outbox):
    order_id, payment = _awaiting_3ds(shop)
    _refund(shop, payment.payment_intent_id, 500)
    outbox.take()

    shop.intent_event("payment_intent.succeeded", payment)

    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 500, "USD", False)]
    assert [sent[0] for sent in outbox.take()] == ["payment_received"]


def test_a_refund_waits_for_an_attempt_that_does_not_know_its_payment_intent(shop):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    assert shop.checkout_session(buyer, order["id"]).status_code == 200
    (payment,) = shop.payments(order["id"])

    assert _refund(shop, "pi_early", payment.amount, event_id="evt_early").json()["status"] == "retrying"
    shop.session_event("checkout.session.completed", payment, payment_intent="pi_early")
    assert run_event("evt_early") == {"status": "processed", "applied": True}

    assert order_state(shop, order["id"])[1] == "refunded"
    assert payment_rows(shop, order["id"]) == [("succeeded", 1999, 1999, "USD", False)]


def test_a_refund_of_someone_elses_payment_is_acknowledged(shop):
    order_id, _payment = _awaiting_3ds(shop)  # open, but its id is known

    assert _refund(shop, "pi_foreign", 1999, event_id="evt_foreign").json() == {
        "status": "processed", "applied": False}

    event = shop.db.query(WebhookEvent).filter_by(event_id="evt_foreign").one()
    assert event.status == "processed"
    assert payment_rows(shop, order_id) == [("requires_action", 1999, 0, "USD", False)]
