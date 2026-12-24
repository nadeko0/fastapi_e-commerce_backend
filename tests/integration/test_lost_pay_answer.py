"""
/pay when Stripe took the money and its answer never arrived.

The attempt then holds a placeholder instead of the PaymentIntent's id. The
webhook finds it by the metadata /pay sent (order_id and payment_id); an event
that cannot be matched ends as failed, which an admin can replay, instead of
being acknowledged and lost; and the reconciliation reports the attempt while
nothing settles it.
"""
import contextlib
import logging
import threading
import time
import uuid
from datetime import timedelta

import pytest
from conftest import engine, requires_postgres
from payment_support import (
    PAY_DECLINED,
    PAY_OK,
    Outbox,
    Shop,
    order_state,
    payment_rows,
    reset_provider,
)
from sqlalchemy import text
from stripe_event_support import run_event

from app import tasks
from app.core.config import settings
from app.models.order import Order
from app.models.payment import Payment, WebhookEvent
from app.services import stripe_events
from app.services.payment.attempts import _provider_idempotency_key
from app.services.payment.exceptions import (
    CardError,
    IdempotencyError,
    PaymentProviderTimeoutError,
)
from app.services.payment.stripe_provider import StripePaymentProvider

ADMIN = "/api/v1/admin"
KEY = "lost-answer-key"


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def outbox(monkeypatch):
    return Outbox(monkeypatch)


@pytest.fixture
def shop(client, db_session, tasks_db, outbox):
    return Shop(client, db_session)


def _lose_answers(monkeypatch, before_losing=lambda intent: None):
    """The provider carries the request out; its answer never arrives."""
    real = StripePaymentProvider.create_payment_intent

    def _lossy(self, **kwargs):
        with contextlib.suppress(CardError):  # a decline is an answer too, and is lost like one
            before_losing(real(self, **kwargs))
        raise PaymentProviderTimeoutError("connection reset while reading the answer")

    monkeypatch.setattr(StripePaymentProvider, "create_payment_intent", _lossy)


def _intent_object(intent):
    """What Stripe reports about the PaymentIntent: the metadata is the one
    the application sent when it created it."""
    return {
        "id": intent.id, "object": "payment_intent", "amount": intent.amount,
        "amount_received": intent.amount, "currency": intent.currency.lower(),
        "metadata": dict(intent.metadata),
    }


def _pay_and_lose_the_answer(shop, monkeypatch, **pay):
    """(buyer, order, the PaymentIntent the provider created)."""
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price="50.00", stock=3))
    with monkeypatch.context() as patched:
        _lose_answers(patched)
        assert shop.pay(buyer, order["id"], key=KEY, **pay).status_code == 503
    (intent,) = StripePaymentProvider._intents_by_id.values()
    return buyer, order, intent


def _age(shop, order_id, minutes):
    """Move the order and its attempts into the past."""
    for row in (*shop.payments(order_id), shop.db.get(Order, order_id)):
        row.created_at -= timedelta(minutes=minutes)
    shop.db.commit()


def _attempt_of_the_previous_release(shop):
    """A charge whose answer 7.1.0 lost: no payment_id in the metadata."""
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price="50.00", stock=3))
    intent = StripePaymentProvider().create_payment_intent(
        amount=5000, currency="USD", payment_method=PAY_OK, confirm=True,
        idempotency_key=_provider_idempotency_key("pay", shop.order(order["id"]), KEY),
        return_url=f"{settings.FRONTEND_URL}/checkout/return?order_id={order['id']}",
        metadata={"order_id": str(order["id"])},
    )
    shop.db.add(Payment(
        order_id=order["id"], payment_intent_id=f"pending-1c-{uuid.uuid4().hex[:24]}",
        idempotency_key=KEY, amount=5000, currency="USD", status="unknown",
    ))
    shop.db.commit()
    return buyer, order, intent


def test_the_webhook_of_a_charge_whose_answer_was_lost_pays_the_order(
    shop, outbox, monkeypatch
):
    buyer, order, intent = _pay_and_lose_the_answer(shop, monkeypatch)
    assert payment_rows(shop, order["id"]) == [("unknown", 5000, 0, "USD", False)]
    outbox.take()

    result = shop.webhook("payment_intent.succeeded", _intent_object(intent))

    assert result.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    (payment,) = shop.payments(order["id"])
    assert (payment.status, payment.payment_intent_id) == ("succeeded", intent.id)
    assert [kind for kind, *_ in outbox.take()] == ["payment_received"]
    # The client's retry gets the stored outcome, and nothing is charged again.
    again = shop.pay(buyer, order["id"], key=KEY)
    assert (again.status_code, again.json()["status"]) == (200, "paid")
    assert list(StripePaymentProvider._intents_by_id) == [intent.id]


def test_a_success_that_lands_before_the_answer_is_lost_is_kept(shop, monkeypatch):
    # The webhook is applied while /pay still waits; /pay's own "unknown" must
    # not overwrite it, or the paid order has no charge to refund.
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price="50.00"))
    with monkeypatch.context() as patched:
        _lose_answers(patched, before_losing=lambda intent: shop.webhook(
            "payment_intent.succeeded", _intent_object(intent)))
        assert shop.pay(buyer, order["id"], key=KEY).status_code == 503

    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 5000, 0, "USD", False)]
    assert shop.refund(shop.admin(), order["id"]).status_code == 200


def test_the_webhook_of_a_lost_decline_ends_the_attempt(shop, monkeypatch):
    buyer, order, intent = _pay_and_lose_the_answer(shop, monkeypatch, token=PAY_DECLINED)

    result = shop.webhook("payment_intent.payment_failed", _intent_object(intent))

    assert result.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order["id"]) == ("new", "failed")
    (payment,) = shop.payments(order["id"])
    assert (payment.status, payment.payment_intent_id) == ("failed", intent.id)
    # Settled, so another card can be tried at once.
    assert shop.pay(buyer, order["id"]).status_code == 200


def test_the_first_charge_is_flagged_when_a_second_key_paid_meanwhile(shop, monkeypatch):
    buyer, order, intent = _pay_and_lose_the_answer(shop, monkeypatch)
    _age(shop, order["id"], settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1)
    assert shop.pay(buyer, order["id"], key="second-key").status_code == 200

    result = shop.webhook("payment_intent.succeeded", _intent_object(intent))

    assert result.json()["requires_manual_review"] is True
    assert payment_rows(shop, order["id"]) == [
        ("succeeded", 5000, 0, "USD", True), ("succeeded", 5000, 0, "USD", False)]


def test_a_charge_reported_after_the_order_expired_is_flagged(shop, monkeypatch, caplog):
    _, order, intent = _pay_and_lose_the_answer(shop, monkeypatch)
    _age(shop, order["id"], settings.CHECKOUT_SESSION_EXPIRE_MINUTES + 1)
    with caplog.at_level(logging.WARNING, logger="app.services.orders"):
        assert tasks.cancel_expired_unpaid_orders() == 1
    assert "may have been charged" in caplog.text

    result = shop.webhook("payment_intent.succeeded", _intent_object(intent))

    assert result.json()["requires_manual_review"] is True
    assert order_state(shop, order["id"]) == ("cancelled", "pending")
    assert payment_rows(shop, order["id"]) == [("succeeded", 5000, 0, "USD", True)]


def test_an_event_of_an_older_attempt_fails_and_can_be_replayed(shop, monkeypatch):
    # An attempt started before payment_id was sent cannot be matched. The
    # event used to be marked processed once the attempt was 5 minutes old.
    monkeypatch.setattr(settings, "STRIPE_EVENT_MAX_RETRIES", 2)
    buyer, order, intent = _attempt_of_the_previous_release(shop)
    _age(shop, order["id"], 20)
    event_id = f"evt_{uuid.uuid4().hex[:24]}"
    shop.webhook_raw("payment_intent.succeeded", _intent_object(intent), event_id=event_id)

    assert [run_event(event_id)["status"] for _ in range(3)] == ["retrying", "retrying", "failed"]

    # The client's retry settles the attempt with the parameters it was made
    # with; the replayed event then finds it.
    assert shop.pay(buyer, order["id"], key=KEY).json()["status"] == "paid"
    replay = shop.client.post(f"{ADMIN}/webhook-events/{event_id}/replay", headers=shop.admin())
    assert replay.status_code == 200, replay.text
    assert run_event(event_id) == {"status": "processed", "applied": True}
    assert shop.db.query(WebhookEvent).filter_by(event_id=event_id).one().status == "processed"
    assert payment_rows(shop, order["id"]) == [("succeeded", 5000, 0, "USD", False)]


def test_the_reconciliation_reports_an_attempt_without_an_answer_until_it_is_settled(
    shop, monkeypatch
):
    _, order, intent = _pay_and_lose_the_answer(shop, monkeypatch)
    _age(shop, order["id"], settings.RECONCILIATION_MIN_AGE_MINUTES + 1)
    admin = shop.admin()

    def _open_discrepancies():
        found = shop.client.get(f"{ADMIN}/reconciliation/discrepancies", headers=admin)
        return [(d["kind"], d["ours"], d["theirs"]) for d in found.json()["items"]]

    assert tasks.check_payment_reconciliation()["opened"] == 1
    assert _open_discrepancies() == [("status", "unknown", None)]

    shop.webhook("payment_intent.succeeded", _intent_object(intent))
    assert tasks.check_payment_reconciliation()["resolved"] == 1
    assert _open_discrepancies() == []


@requires_postgres
def test_pay_and_the_event_about_its_attempt_do_not_deadlock(shop, monkeypatch):
    """The event holds the order and is about to write the payments row when
    /pay gets its answer and writes the same row. /pay has to wait for the
    order before it touches the row; the other way round PostgreSQL aborts one
    of the two."""
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price="50.00"))
    event_id = f"evt_{uuid.uuid4().hex[:24]}"
    event_has_the_order = threading.Event()
    outcome = {}
    real_store = stripe_events._store_intent_id
    real_create = StripePaymentProvider.create_payment_intent

    def _pay_waits_for_a_lock():
        with engine.connect() as connection:
            return connection.execute(text(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )).scalar_one() > 0

    def _store_once_pay_waits(payment_row, object_data):
        event_has_the_order.set()
        deadline = time.monotonic() + 15
        while not _pay_waits_for_a_lock() and time.monotonic() < deadline:
            time.sleep(0.02)
        real_store(payment_row, object_data)

    def _event_arrives_during_the_call(self, **kwargs):
        intent = real_create(self, **kwargs)
        shop.webhook_raw("payment_intent.succeeded", _intent_object(intent), event_id=event_id)
        worker.start()
        assert event_has_the_order.wait(15)
        return intent

    worker = threading.Thread(target=lambda: outcome.update(run_event(event_id)), daemon=True)
    monkeypatch.setattr(stripe_events, "_store_intent_id", _store_once_pay_waits)
    monkeypatch.setattr(
        StripePaymentProvider, "create_payment_intent", _event_arrives_during_the_call)

    paid = shop.pay(buyer, order["id"], key=KEY)
    worker.join(30)

    assert (paid.status_code, outcome) == (200, {"status": "processed", "applied": True})
    assert order_state(shop, order["id"]) == ("confirmed", "paid")
    assert payment_rows(shop, order["id"]) == [("succeeded", 5000, 0, "USD", False)]


def test_a_refused_fresh_checkout_attempt_is_left_unknown_like_a_pay_attempt(shop, monkeypatch):
    def _refuse(self, **kwargs):
        raise IdempotencyError("Keys for idempotent requests can only be used with the same parameters")

    monkeypatch.setattr(StripePaymentProvider, "create_checkout_session", _refuse)
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())

    assert shop.checkout_session(buyer, order["id"]).status_code == 409
    assert [p.status for p in shop.payments(order["id"])] == ["unknown"]
