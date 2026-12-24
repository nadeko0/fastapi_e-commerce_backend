"""
The periodic tasks when something goes wrong: one order that cannot be expired,
a Stripe that does not answer, a request whose process died before it closed
the order's other attempts, a worker that was down for a while.
"""
from datetime import timedelta

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from payment_support import PAY_3DS, Shop, order_state, reset_provider

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.models.order import Order
from app.models.payment import WebhookEvent
from app.services import stripe_events
from app.services.payment.exceptions import PaymentProviderTimeoutError
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import CheckoutSessionStatus, PaymentIntentStatus

EXPIRED = settings.UNPAID_ORDER_EXPIRE_MINUTES + 1
STALE = settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1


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


def _expired_orders(shop, count):
    buyer = shop.buyer()
    ids = [shop.order_of(buyer, shop.product())["id"] for _ in range(count)]
    for order_id in ids:
        _age(shop, order_id, EXPIRED)
    return ids


def _fail_for(monkeypatch, order_id, error):
    real = tasks.cancel_order_and_restock

    def cancel(db, order):
        if order.id == order_id:
            raise error
        return real(db, order)

    monkeypatch.setattr(tasks, "cancel_order_and_restock", cancel)


def test_one_order_that_fails_does_not_keep_the_others_from_expiring(shop, monkeypatch, caplog):
    bad, good = _expired_orders(shop, 2)
    _fail_for(monkeypatch, bad, RuntimeError("unexpected"))

    assert tasks.cancel_expired_unpaid_orders() == 1

    assert order_state(shop, bad)[0] == "new"
    assert order_state(shop, good)[0] == "cancelled"
    assert f"Order {bad} could not be expired" in caplog.text


def test_the_time_limit_of_the_task_still_ends_it(shop, monkeypatch):
    first, second = _expired_orders(shop, 2)
    _fail_for(monkeypatch, first, SoftTimeLimitExceeded())

    with pytest.raises(SoftTimeLimitExceeded):
        tasks.cancel_expired_unpaid_orders()

    assert order_state(shop, second)[0] == "new"


def test_with_stripe_down_orders_without_an_attempt_expire_and_the_run_ends(shop, monkeypatch):
    buyer = shop.buyer()
    orders = [shop.order_of(buyer, shop.product())["id"] for _ in range(3)]
    for order_id in orders[:2]:
        assert shop.pay(buyer, order_id, token=PAY_3DS).status_code == 200
    for order_id in orders:
        _age(shop, order_id, EXPIRED)
    clock, asked = [0.0], []

    def times_out(self, intent_id):
        asked.append(intent_id)
        clock[0] += 75  # the timeouts and retries of one call
        raise PaymentProviderTimeoutError("connect timeout")

    monkeypatch.setattr(StripePaymentProvider, "cancel_payment_intent", times_out)
    monkeypatch.setattr(tasks.time, "monotonic", lambda: clock[0])
    with tasks.task_session() as db:
        assert tasks.expire_unpaid_orders(db) == 1

    assert order_state(shop, orders[2])[0] == "cancelled"
    assert len(asked) == 1


@pytest.fixture
def lost_background_tasks(monkeypatch):
    """The process dies after its commit: the closing it had queued is lost."""
    for module in ("app.services.payment.order_state", "app.api.v1.orders.manage"):
        monkeypatch.setattr(f"{module}.close_attempts_at_provider", lambda *a, **k: True)


def _paid_with_an_open_session(shop):
    buyer = shop.buyer()
    order_id = shop.order_of(buyer, shop.product())["id"]
    assert shop.checkout_session(buyer, order_id).status_code == 200
    (attempt,) = shop.payments(order_id)
    order = shop.db.get(Order, order_id)
    order.status, order.payment_status = "confirmed", "paid"
    shop.db.commit()
    return order_id, StripePaymentProvider._sessions_by_id[attempt.checkout_session_id]


def test_an_open_session_of_a_paid_order_is_closed_later(shop):
    order_id, session = _paid_with_an_open_session(shop)
    tasks.cancel_expired_unpaid_orders()
    assert session.status == CheckoutSessionStatus.OPEN  # its request may still do it
    _age(shop, order_id, STALE)

    tasks.cancel_expired_unpaid_orders()

    assert session.status == CheckoutSessionStatus.EXPIRED
    assert order_state(shop, order_id) == ("confirmed", "paid")


def test_an_open_3ds_step_of_an_order_an_admin_cancelled_is_closed_later(
    shop, lost_background_tasks
):
    buyer = shop.buyer()
    order_id = shop.order_of(buyer, shop.product())["id"]
    assert shop.pay(buyer, order_id, token=PAY_3DS).status_code == 200
    assert shop.set_status(shop.admin(), order_id, "cancelled").status_code == 200
    (intent,) = StripePaymentProvider._intents_by_id.values()
    assert intent.status == PaymentIntentStatus.REQUIRES_ACTION
    _age(shop, order_id, STALE)

    tasks.cancel_expired_unpaid_orders()

    assert intent.status == PaymentIntentStatus.CANCELED


def test_a_leftover_attempt_is_asked_about_for_a_day_only(shop):
    order_id, session = _paid_with_an_open_session(shop)
    _age(shop, order_id, 24 * 60 + 1)

    tasks.cancel_expired_unpaid_orders()

    assert session.status == CheckoutSessionStatus.OPEN


def test_the_event_sweeper_holds_no_transaction_while_it_publishes(shop, monkeypatch):
    shop.db.add(WebhookEvent(
        event_id="evt_stuck", event_type="payment_intent.succeeded", payload="{}",
        status="received", last_error=stripe_events.NOT_ENQUEUED, updated_at=utc_now(),
    ))
    shop.db.commit()
    open_while_publishing = []
    with tasks.task_session() as db:
        monkeypatch.setattr(
            stripe_events, "enqueue_event",
            lambda _id: open_while_publishing.append(db.in_transaction()) or True)
        assert stripe_events.enqueue_stuck_events(db) == 1

    assert open_while_publishing == [False]


def test_a_message_of_an_interval_task_expires_before_the_next_one():
    intervals = {
        name: entry for name, entry in tasks.celery.conf.beat_schedule.items()
        if isinstance(entry["schedule"], timedelta)
    }
    assert len(intervals) == 4
    for name, entry in intervals.items():
        interval = entry["schedule"].total_seconds()
        assert interval / 2 < entry["options"]["expires"] < interval, name
