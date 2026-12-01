"""
Stripe Radar early fraud warnings (radar.early_fraud_warning.*): recorded
against the payment they name, for an admin to act on. Nothing else changes:
the order and payment are left as they are, and nothing is refunded
automatically.
"""
import logging
import time
import uuid
from datetime import UTC, datetime

import pytest
from payment_support import (
    Outbox,
    Shop,
    order_state,
    payment_rows,
    reset_provider,
)
from stripe_event_support import run_event

from app.core.config import settings
from app.models.payment import WebhookEvent
from app.models.payment_ledger import PaymentFraudWarning
from app.services.payment.stripe_provider import StripePaymentProvider

CREATED = 1_795_000_000  # 2026-11-18 11:06:40 UTC
ADMIN_PAYMENTS = "/api/v1/admin/payments"


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def shop(client, db_session):
    return Shop(client, db_session)


@pytest.fixture
def outbox(monkeypatch):
    return Outbox(monkeypatch)


@pytest.fixture
def non_utc_timezone(monkeypatch):
    """A process timezone that is not UTC, for the reported-time test."""
    try:
        with monkeypatch.context() as context:
            context.setenv("TZ", "America/New_York")
            time.tzset()
            yield
    finally:
        time.tzset()


@pytest.fixture
def paid(shop):
    product = shop.product(price="19.99", stock=4)
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"]).status_code == 200
    return {"order": order, "buyer": buyer, "product": product,
            "payment": shop.payments(order["id"])[0], "admin": shop.admin()}


def _warning(payment, *, warning_id="issfr_test_1",
             fraud_type="made_with_stolen_card", actionable=True,
             created=CREATED, payment_intent=None, charge=None):
    return {
        "id": warning_id,
        "object": "early_fraud_warning",
        "actionable": actionable,
        "charge": charge or f"ch_{uuid.uuid4().hex[:24]}",
        "created": created,
        "fraud_type": fraud_type,
        "livemode": False,
        "payment_intent": payment.payment_intent_id if payment_intent is None else payment_intent,
    }


def _warnings(shop):
    shop.db.expire_all()
    return shop.db.query(PaymentFraudWarning).order_by(PaymentFraudWarning.id).all()


def test_created_stores_every_reported_field(shop, paid):
    response = shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "processed", "applied": True}
    (warning,) = _warnings(shop)
    assert (warning.payment_id, warning.warning_id, warning.fraud_type,
            warning.actionable, warning.reported_at) == (
        paid["payment"].id, "issfr_test_1", "made_with_stolen_card", True,
        datetime.fromtimestamp(CREATED, UTC))


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset is Unix-only; CI runs it")
def test_the_reported_time_is_utc_whatever_the_process_timezone(
    shop, paid, non_utc_timezone
):
    # EarlyFraudWarning.created is a Unix timestamp: read in the process's
    # local timezone it would be stored shifted by the UTC offset.
    response = shop.webhook("radar.early_fraud_warning.created", _warning(
        paid["payment"], warning_id="issfr_tz"))

    assert response.status_code == 200, response.text
    (warning,) = _warnings(shop)
    assert warning.reported_at == datetime.fromtimestamp(CREATED, UTC)


def test_updated_changes_the_same_row(shop, paid):
    shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))
    response = shop.webhook("radar.early_fraud_warning.updated", _warning(
        paid["payment"], fraud_type="misc", actionable=False))

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": True}
    (warning,) = _warnings(shop)
    assert (warning.warning_id, warning.fraud_type, warning.actionable) == (
        "issfr_test_1", "misc", False)


def test_a_warning_changes_nothing_else_and_refunds_nothing(shop, paid, outbox):
    order_id = paid["order"]["id"]
    before = (order_state(shop, order_id), payment_rows(shop, order_id))
    outbox.take()

    response = shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))

    assert response.status_code == 200
    assert (order_state(shop, order_id), payment_rows(shop, order_id)) == before
    assert StripePaymentProvider._refunds_by_id == {}
    assert outbox.take() == []


def test_an_expanded_payment_intent_object_finds_the_payment(shop, paid):
    response = shop.webhook("radar.early_fraud_warning.created", _warning(
        paid["payment"],
        payment_intent={"id": paid["payment"].payment_intent_id, "object": "payment_intent"},
    ))

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": True}
    assert _warnings(shop)[0].payment_id == paid["payment"].id


def test_a_non_boolean_actionable_and_a_boolean_created_are_stored_as_not_reported(
    shop, paid
):
    response = shop.webhook("radar.early_fraud_warning.created", _warning(
        paid["payment"], warning_id="issfr_odd_types", actionable="yes",
        fraud_type=17, created=True))

    assert response.status_code == 200
    (warning,) = _warnings(shop)
    assert (warning.fraud_type, warning.actionable, warning.reported_at) == (None, None, None)


def test_a_missing_created_is_stored_as_not_reported(shop, paid):
    obj = _warning(paid["payment"], warning_id="issfr_no_created")
    del obj["created"]

    response = shop.webhook("radar.early_fraud_warning.created", obj)

    assert response.status_code == 200
    (warning,) = _warnings(shop)
    assert warning.reported_at is None


def test_a_warning_without_payment_intent_is_logged_and_acknowledged(
    shop, paid, caplog
):
    buyer_email = paid["buyer"].email
    obj = _warning(paid["payment"], warning_id="issfr_no_pi", payment_intent=None,
                   charge="ch_no_pi_1")
    obj["payment_intent"] = None

    with caplog.at_level(logging.ERROR, logger="app.services.stripe_events"):
        response = shop.webhook("radar.early_fraud_warning.created", obj)

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": False}
    assert _warnings(shop) == []
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("issfr_no_pi" in msg and "ch_no_pi_1" in msg for msg in errors)
    assert all(buyer_email not in msg for msg in errors)


def test_an_unmatched_warning_retries_and_fails_with_the_ids_in_the_error(
    shop, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "STRIPE_EVENT_MAX_RETRIES", 2)
    event_id = f"evt_{uuid.uuid4().hex[:24]}"
    obj = _warning(None, warning_id="issfr_missing", payment_intent="pi_never_recorded")

    assert shop.webhook("radar.early_fraud_warning.created", obj,
                        event_id=event_id).json() == {"status": "retrying"}
    assert run_event(event_id) == {"status": "retrying"}
    with caplog.at_level(logging.ERROR, logger="app.services.stripe_events"):
        assert run_event(event_id) == {"status": "failed"}

    shop.db.expire_all()
    row = shop.db.query(WebhookEvent).filter_by(event_id=event_id).one()
    assert row.status == "failed" and row.attempts == 3
    assert "issfr_missing" in row.last_error and "pi_never_recorded" in row.last_error
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("issfr_missing" in msg and "pi_never_recorded" in msg for msg in errors)
    assert _warnings(shop) == []


def test_the_warning_is_audited_with_ids_only(shop, paid, caplog):
    with caplog.at_level(logging.WARNING, logger="app.audit"):
        shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))

    [event] = [r for r in caplog.records
               if r.name == "app.audit" and getattr(r, "event", None) == "payment.fraud_warning"]
    assert event.levelno == logging.WARNING
    assert (event.payment_id, event.order_id, event.warning_id) == (
        paid["payment"].id, paid["order"]["id"], "issfr_test_1")
    assert (event.fraud_type, event.actionable) == ("made_with_stolen_card", True)
    assert paid["buyer"].email not in event.getMessage() + repr(event.__dict__)


def test_the_admin_order_view_shows_the_warning(shop, paid):
    shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))

    response = shop.client.get(
        f"/api/v1/orders/{paid['order']['id']}/payments", headers=paid["admin"])

    assert response.status_code == 200, response.text
    (payment,) = response.json()["items"]
    assert payment["fraud_warnings"] == [{
        "id": "issfr_test_1", "fraud_type": "made_with_stolen_card", "actionable": True,
        "reported_at": "2026-11-18T11:06:40Z",
        "created_at": payment["fraud_warnings"][0]["created_at"],
        "updated_at": payment["fraud_warnings"][0]["updated_at"],
    }]


def test_the_admin_payment_list_shows_and_filters_on_warnings(shop, paid):
    # A second, paid attempt without a warning.
    other_product = shop.product(price="10.00", stock=4)
    other_buyer = shop.buyer()
    other_order = shop.order_of(other_buyer, other_product)
    assert shop.pay(other_buyer, other_order["id"]).status_code == 200
    other_payment = shop.payments(other_order["id"])[0]
    shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))
    # Two warnings on one charge still count it once (EXISTS, not a join).
    shop.webhook("radar.early_fraud_warning.created", _warning(
        paid["payment"], warning_id="issfr_test_2"))

    everything = shop.client.get(ADMIN_PAYMENTS, headers=paid["admin"])
    assert everything.status_code == 200, everything.text
    by_id = {item["id"]: item for item in everything.json()["items"]}
    assert by_id[paid["payment"].id]["has_fraud_warning"] is True
    assert by_id[other_payment.id]["has_fraud_warning"] is False

    with_warning = shop.client.get(
        f"{ADMIN_PAYMENTS}?has_fraud_warning=true", headers=paid["admin"])
    assert with_warning.status_code == 200
    assert [item["id"] for item in with_warning.json()["items"]] == [paid["payment"].id]
    assert with_warning.json()["total"] == 1

    without_warning = shop.client.get(
        f"{ADMIN_PAYMENTS}?has_fraud_warning=false", headers=paid["admin"])
    assert without_warning.status_code == 200
    assert [item["id"] for item in without_warning.json()["items"]] == [other_payment.id]
    assert without_warning.json()["total"] == 1


def test_a_late_created_event_does_not_undo_an_update(shop, paid):
    # Stripe does not guarantee delivery order: the .updated can arrive first.
    shop.webhook("radar.early_fraud_warning.updated", _warning(
        paid["payment"], fraud_type="misc", actionable=False))

    response = shop.webhook("radar.early_fraud_warning.created", _warning(paid["payment"]))

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": False}
    (warning,) = _warnings(shop)
    assert (warning.fraud_type, warning.actionable) == ("misc", False)


@pytest.mark.parametrize("warning_id", [None, "", 42])
def test_a_warning_without_a_usable_id_is_logged_and_acknowledged(
    shop, paid, caplog, warning_id
):
    obj = _warning(paid["payment"], charge="ch_no_id_1")
    obj["id"] = warning_id

    with caplog.at_level(logging.ERROR, logger="app.services.stripe_events"):
        response = shop.webhook("radar.early_fraud_warning.created", obj)

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": False}
    assert _warnings(shop) == []
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("without an id" in msg and "ch_no_id_1" in msg for msg in errors)
