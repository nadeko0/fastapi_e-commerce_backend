"""
A refund or a lost dispute whose event is applied before the success of the
charge it returns: Stripe does not deliver events in order. The order must end
as it would have the other way round, and never go out unpaid.
"""
import pytest
from conftest import scaled_examples
from hypothesis import HealthCheck, given
from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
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


def _refund(shop, intent_id, amount, event_id=None, refund_id="re_early"):
    return shop.webhook("refund.created", {
        "id": refund_id, "object": "refund", "amount": amount, "currency": "usd",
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


@hyp_settings(max_examples=scaled_examples(20), deadline=None,
              suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(sequence=st.lists(st.sampled_from(["succeeded", "failed", "refund_part", "refund_full"]), min_size=1, max_size=6))
def test_events_in_any_order_and_repeated_keep_the_money_right(shop, sequence):
    order_id, payment = _awaiting_3ds(shop)
    intent_id, amount = payment.payment_intent_id, payment.amount
    for name in sequence:  # a name seen again is a redelivery of the same event
        event_id = f"evt_{name}_{intent_id}"
        if name.startswith("refund"):
            part = amount if name == "refund_full" else amount // 4
            _refund(shop, intent_id, part, event_id=event_id, refund_id=f"re_{name}_{intent_id}")
        else:
            event_type = "succeeded" if name == "succeeded" else "payment_failed"
            shop.intent_event(f"payment_intent.{event_type}", payment, event_id=event_id)

    order_status, payment_status = order_state(shop, order_id)
    [(attempt_status, _amount, refunded, _currency, _flagged)] = payment_rows(shop, order_id)
    assert 0 <= refunded <= amount
    if "succeeded" in sequence:
        assert attempt_status == "succeeded"
        assert payment_status == ("refunded" if refunded == amount else "paid")
    else:
        assert order_status == "new"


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
