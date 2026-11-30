"""
Disputes (chargebacks) of a charge, reported by Stripe as charge.dispute.*
events (app/api/v1/orders.py). Follows WooCommerce's Stripe gateway
semantics, mapped onto this app's order model:

- charge.dispute.created puts the order on hold for review: its status and
  payment_status are left as they are, but it cannot be moved on
  (fulfilled) and its charge cannot be refunded while the dispute is open
  - refunding a disputed charge returns the money twice (Stripe: the
  dispute's amount is already withdrawn from the balance).
- charge.dispute.closed records the outcome: lost means the money went
  back to the customer through their bank, so the order becomes refunded;
  won and warning_closed (an inquiry that never became a chargeback) lift
  the hold. A closed dispute is final: an event for it that arrives late,
  out of order, does not reopen it. An open one only moves forward: a late
  event with an earlier status (created after updated) is ignored.
"""
import logging
import uuid
from datetime import timedelta

import pytest
from payment_support import (
    PAY_3DS,
    PAY_DECLINED,
    Outbox,
    Shop,
    order_state,
    payment_rows,
    reset_provider,
)
from stripe_event_support import run_event

from app.core.config import settings
from app.models.payment import WebhookEvent
from app.models.payment_ledger import PaymentDispute, PaymentRefund
from app.services.payment.stripe_provider import StripePaymentProvider


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def outbox(monkeypatch):
    return Outbox(monkeypatch)


@pytest.fixture
def shop(client, db_session, monkeypatch):
    return Shop(client, db_session)


@pytest.fixture
def paid(shop):
    product = shop.product(price="19.99", stock=4)
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"]).status_code == 200
    return {"order": order, "buyer": buyer, "admin": shop.admin(), "product": product,
            "payment": shop.payments(order["id"])[0]}


def _dispute(payment, status, dispute_id="du_test_1", amount=None, reason="fraudulent"):
    return {"id": dispute_id, "object": "dispute",
            "amount": payment.amount if amount is None else amount,
            "currency": payment.currency.lower(), "charge": f"ch_{uuid.uuid4().hex[:24]}",
            "payment_intent": payment.payment_intent_id, "status": status, "reason": reason}


def _disputes(shop):
    shop.db.expire_all()
    return [(d.dispute_id, d.status, d.closed_at is not None)
            for d in shop.db.query(PaymentDispute).order_by(PaymentDispute.id)]


def test_a_dispute_puts_the_order_on_hold_without_changing_it(shop, paid, outbox):
    order_id = paid["order"]["id"]
    outbox.take()

    response = shop.webhook("charge.dispute.created", _dispute(paid["payment"], "needs_response"))

    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "processed", "applied": True, "requires_manual_review": True}
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert _disputes(shop) == [("du_test_1", "needs_response", False)]
    # Not refunded: the dispute already took the money back from us.
    refund = shop.refund(paid["admin"], order_id)
    assert refund.status_code == 409, refund.text
    assert "disput" in refund.json()["detail"]
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]
    # Not fulfilled while on hold; cancelling (and restocking) is allowed.
    moved = shop.set_status(paid["admin"], order_id, "processing")
    assert moved.status_code == 409, moved.text
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert outbox.take() == []


@pytest.mark.parametrize("outcome", ["won", "warning_closed"])
def test_a_dispute_closed_in_our_favour_lifts_the_hold(shop, paid, outcome):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "warning_needs_response"))
    shop.webhook("charge.dispute.updated", _dispute(paid["payment"], "under_review"))
    assert _disputes(shop) == [("du_test_1", "under_review", False)]

    response = shop.webhook("charge.dispute.closed", _dispute(paid["payment"], outcome))

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert _disputes(shop) == [("du_test_1", outcome, True)]
    assert shop.set_status(paid["admin"], order_id, "processing").status_code == 200
    assert shop.refund(paid["admin"], order_id, amount="1.00").status_code == 200


def test_a_lost_dispute_refunds_the_order(shop, paid, outbox):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "needs_response"))
    outbox.take()

    response = shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost"))

    assert response.status_code == 200
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    # Not a refund of ours: amount_refunded counts refunds only.
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]
    assert _disputes(shop) == [("du_test_1", "lost", True)]
    # Nothing more to refund, and the order cannot be paid again.
    assert shop.refund(paid["admin"], order_id).status_code == 409
    assert shop.pay(paid["buyer"], order_id).status_code == 409
    # Stock is not returned: the goods may well have been shipped.
    assert shop.stock(paid["product"]) == 3


def test_a_closed_dispute_is_not_reopened_by_a_late_event(shop, paid):
    order_id = paid["order"]["id"]
    # closed overtakes created: Stripe does not deliver events in order.
    shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "won"))

    for event_type, status in (("charge.dispute.created", "needs_response"),
                               ("charge.dispute.updated", "under_review"),
                               ("charge.dispute.funds_withdrawn", "needs_response")):
        response = shop.webhook(event_type, _dispute(paid["payment"], status))
        assert response.status_code == 200
        assert response.json() == {"status": "processed", "applied": False}

    assert _disputes(shop) == [("du_test_1", "won", True)]
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert shop.set_status(paid["admin"], order_id, "processing").status_code == 200


def test_an_earlier_open_status_arriving_late_does_not_move_the_dispute_back(shop, paid):
    # updated overtakes created and funds_withdrawn, which report needs_response.
    shop.webhook("charge.dispute.updated", _dispute(paid["payment"], "under_review"))

    for event_type in ("charge.dispute.created", "charge.dispute.funds_withdrawn"):
        response = shop.webhook(event_type, _dispute(paid["payment"], "needs_response"))
        assert response.status_code == 200
        assert response.json() == {"status": "processed", "applied": False}

    assert _disputes(shop) == [("du_test_1", "under_review", False)]


def test_an_inquiry_escalating_to_a_chargeback_moves_forward(shop, paid):
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "warning_under_review"))
    shop.webhook("charge.dispute.updated", _dispute(paid["payment"], "needs_response"))

    assert _disputes(shop) == [("du_test_1", "needs_response", False)]


def test_a_dispute_status_stripe_adds_later_is_stored_as_received(shop, paid):
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "under_review"))
    shop.webhook("charge.dispute.updated", _dispute(paid["payment"], "new_open_status"))
    shop.webhook("charge.dispute.updated", _dispute(paid["payment"], "needs_response"))

    assert _disputes(shop) == [("du_test_1", "needs_response", False)]


def test_a_lost_dispute_is_not_undone_by_a_late_open_or_closing_event(shop, paid):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost"))
    for event_type, status in (
        ("charge.dispute.created", "needs_response"),
        ("charge.dispute.updated", "under_review"),
        ("charge.dispute.closed", "warning_closed"),
    ):
        response = shop.webhook(event_type, _dispute(paid["payment"], status))
        assert response.status_code == 200
        assert response.json() == {"status": "processed", "applied": False}

    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert _disputes(shop) == [("du_test_1", "lost", True)]


@pytest.mark.parametrize("event_type", ["charge.dispute.funds_reinstated", "charge.dispute.closed"])
def test_a_lost_dispute_reversed_to_won_recomputes_payment_status(shop, paid, event_type):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "needs_response"))
    shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost"))
    assert order_state(shop, order_id) == ("confirmed", "refunded")

    reversal = shop.webhook(event_type, _dispute(paid["payment"], "won"))

    assert reversal.status_code == 200
    assert reversal.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert _disputes(shop) == [("du_test_1", "won", True)]
    # A late lost event arriving after won does not undo the win.
    late_lost = shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost"))
    assert late_lost.json() == {"status": "processed", "applied": False}
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert shop.set_status(paid["admin"], order_id, "processing").status_code == 200


def test_a_late_win_keeps_refunded_when_refunds_already_cover_the_charge(shop, paid):
    order_id = paid["order"]["id"]
    assert shop.refund(paid["admin"], order_id, amount="19.99").status_code == 200
    shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost", amount=500))
    assert order_state(shop, order_id) == ("confirmed", "refunded")

    reversal = shop.webhook("charge.dispute.funds_reinstated", _dispute(paid["payment"], "won", amount=500))

    assert reversal.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert _disputes(shop) == [("du_test_1", "won", True)]


def test_a_late_win_after_partial_refund_and_partial_loss_returns_to_paid(shop, paid):
    order_id = paid["order"]["id"]
    assert shop.refund(paid["admin"], order_id, amount="5.00").status_code == 200
    shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost", amount=1499))
    assert order_state(shop, order_id) == ("confirmed", "refunded")

    reversal = shop.webhook(
        "charge.dispute.funds_reinstated", _dispute(paid["payment"], "won", amount=1499)
    )

    assert reversal.json() == {"status": "processed", "applied": True}
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert _disputes(shop) == [("du_test_1", "won", True)]


def test_a_dispute_on_a_partially_refunded_charge_still_holds_the_rest(shop, paid):
    order_id = paid["order"]["id"]
    assert shop.refund(paid["admin"], order_id, amount="5.00").status_code == 200
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "needs_response", amount=1499))

    assert shop.refund(paid["admin"], order_id, amount="1.00").status_code == 409
    shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost", amount=1499))
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 500, "USD", False)]


def test_an_admin_may_cancel_an_order_on_hold(shop, paid):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "needs_response"))

    response = shop.set_status(paid["admin"], order_id, "cancelled")

    assert response.status_code == 200, response.text
    assert order_state(shop, order_id) == ("cancelled", "paid")
    assert shop.stock(paid["product"]) == 4


def test_a_dispute_without_payment_intent_is_acknowledged(shop, paid):
    obj = {
        "id": "du_x", "object": "dispute", "amount": 100, "currency": "usd",
        "payment_intent": None, "status": "needs_response",
    }
    response = shop.webhook("charge.dispute.created", obj)

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": False}
    assert _disputes(shop) == []


def test_an_unmatched_dispute_event_retries_and_applies_once_payment_arrives(shop):
    # Checkout Session created (placeholder payment_intent_id) before completion lands.
    product = shop.product(price="19.99", stock=4)
    buyer = shop.buyer()
    order = shop.order_of(buyer, product)
    assert shop.checkout_session(buyer, order["id"]).status_code == 200
    (payment,) = shop.payments(order["id"])

    event_id = f"evt_{uuid.uuid4().hex[:24]}"
    dispute_obj = {
        "id": "du_early_1", "object": "dispute", "amount": 1999, "currency": "usd",
        "payment_intent": "pi_checkout_late_1", "status": "needs_response",
        "reason": "fraudulent",
    }
    first = shop.webhook("charge.dispute.created", dispute_obj, event_id=event_id)

    assert first.status_code == 200
    assert first.json() == {"status": "retrying"}
    row = shop.db.query(WebhookEvent).filter_by(event_id=event_id).one()
    assert row.status == "retrying" and row.attempts == 1
    assert "du_early_1" in row.last_error and "pi_checkout_late_1" in row.last_error

    # Now checkout.session.completed arrives and backfills payment_intent_id.
    assert shop.session_event(
        "checkout.session.completed", payment, payment_intent="pi_checkout_late_1"
    ).status_code == 200

    retried = run_event(event_id)
    assert retried == {"status": "processed", "applied": True, "requires_manual_review": True}
    assert _disputes(shop) == [("du_early_1", "needs_response", False)]
    shop.db.expire_all()
    assert shop.db.query(WebhookEvent).filter_by(event_id=event_id).one().status == "processed"


def test_an_unmatched_dispute_event_exhausting_retries_fails_with_error_log(
    shop, monkeypatch, caplog
):
    monkeypatch.setattr(settings, "STRIPE_EVENT_MAX_RETRIES", 2)
    event_id = f"evt_{uuid.uuid4().hex[:24]}"
    customer_email = "secret-dispute-buyer@example.com"
    customer_name = "Secret Buyer Name"
    obj = {
        "id": "du_missing_pi", "object": "dispute", "amount": 500, "currency": "usd",
        "payment_intent": "pi_never_recorded", "status": "needs_response",
        "receipt_email": customer_email,
        "evidence": {"customer_name": customer_name, "customer_email_address": customer_email},
        "evidence_details": {"due_by": 1_795_000_000, "has_evidence": False},
    }

    assert shop.webhook("charge.dispute.created", obj, event_id=event_id).json() == {
        "status": "retrying"
    }
    assert run_event(event_id) == {"status": "retrying"}
    with caplog.at_level(logging.ERROR, logger="app.services.stripe_events"):
        last = run_event(event_id)

    assert last == {"status": "failed"}
    shop.db.expire_all()
    row = shop.db.query(WebhookEvent).filter_by(event_id=event_id).one()
    assert row.status == "failed" and row.attempts == 3
    assert "du_missing_pi" in row.last_error and "pi_never_recorded" in row.last_error
    assert customer_email not in row.last_error and customer_name not in row.last_error
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert any("du_missing_pi" in msg and "pi_never_recorded" in msg for msg in errors)
    assert all(customer_email not in msg and customer_name not in msg for msg in errors)
    assert _disputes(shop) == []


@pytest.mark.parametrize("inquiry_status", ["warning_needs_response", "warning_under_review"])
def test_an_inquiry_holds_fulfilment_but_allows_refund(shop, paid, inquiry_status):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], inquiry_status))

    # Fulfilment is still blocked while the inquiry is open.
    moved = shop.set_status(paid["admin"], order_id, "processing")
    assert moved.status_code == 409

    # A full refund is allowed to close the inquiry without a dispute fee.
    refund = shop.refund(paid["admin"], order_id)
    assert refund.status_code == 200, refund.text
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    shop.db.expire_all()
    (refund_row,) = shop.db.query(PaymentRefund).all()
    assert refund_row.requires_manual_review is False

    # Closing the inquiry lifts the hold.
    closed = shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "warning_closed"))
    assert closed.json() == {"status": "processed", "applied": True}
    assert _disputes(shop) == [("du_test_1", "warning_closed", True)]


def test_an_inquiry_escalating_to_formal_dispute_blocks_refunds(shop, paid):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "warning_under_review"))
    assert shop.refund(paid["admin"], order_id, amount="1.00").status_code == 200

    shop.webhook("charge.dispute.updated", _dispute(paid["payment"], "needs_response"))

    blocked = shop.refund(paid["admin"], order_id, amount="1.00")
    assert blocked.status_code == 409


def test_a_partial_lost_dispute_keeps_order_paid_and_shrinks_refundable(shop, paid):
    order_id = paid["order"]["id"]
    payment = paid["payment"]
    shop.webhook("charge.dispute.created", _dispute(payment, "needs_response", amount=500))
    shop.webhook("charge.dispute.closed", _dispute(payment, "lost", amount=500))
    StripePaymentProvider.lose_dispute(payment.payment_intent_id, amount=500, dispute_id="du_test_1")

    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]

    # Partial refund that does not reach the remaining 14.99 keeps the order paid.
    partial = shop.refund(paid["admin"], order_id, amount="4.99")
    assert partial.status_code == 200, partial.text
    assert order_state(shop, order_id) == ("confirmed", "paid")

    # Unpatched mock enforces the reduced refundable balance (10.00 USD left).
    over = shop.refund(paid["admin"], order_id, amount="11.00")
    assert over.status_code == 400
    assert over.json()["detail"] == (
        "Refund amount exceeds the refundable amount of this payment (10.00 USD)"
    )

    # Full refund of what remains (amount omitted) refunds only 10.00 and finishes the order.
    rest = shop.refund(paid["admin"], order_id)
    assert rest.status_code == 200, rest.text
    assert rest.json()["amount"] == "10.00"
    assert rest.json()["payment_status"] == "refunded"
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1499, "USD", False)]


def test_multiple_partial_lost_disputes_reaching_charge_mark_refunded(shop, paid):
    order_id = paid["order"]["id"]
    shop.webhook(
        "charge.dispute.closed", _dispute(paid["payment"], "lost", dispute_id="du_1", amount=1000)
    )
    assert order_state(shop, order_id) == ("confirmed", "paid")

    shop.webhook(
        "charge.dispute.closed", _dispute(paid["payment"], "lost", dispute_id="du_2", amount=999)
    )
    assert order_state(shop, order_id) == ("confirmed", "refunded")


def test_replay_of_pending_full_refund_after_partial_lost_dispute(shop, paid, monkeypatch):
    from app.services.payment.types import RefundStatus

    order_id = paid["order"]["id"]
    payment = paid["payment"]
    shop.webhook("charge.dispute.closed", _dispute(payment, "lost", amount=500))
    StripePaymentProvider.lose_dispute(payment.payment_intent_id, amount=500, dispute_id="du_test_1")
    real_refund = StripePaymentProvider.create_refund

    def _pending_refund(self, **kwargs):
        refund = real_refund(self, **kwargs)
        refund.status = RefundStatus.PENDING
        return refund

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _pending_refund)
    key = uuid.uuid4().hex
    first = shop.refund(paid["admin"], order_id, key=key)
    assert first.status_code == 200
    assert first.json()["amount"] == "14.99"
    assert order_state(shop, order_id) == ("confirmed", "paid")

    # Replay with omitted amount sends identical parameters (None) and returns the cached refund.
    replay = shop.refund(paid["admin"], order_id, key=key)
    assert replay.status_code == 200
    assert replay.json()["id"] == first.json()["id"]

    # Reusing the key with an explicit amount violates parameter parity (409).
    mismatch = shop.refund(paid["admin"], order_id, amount="14.99", key=key)
    assert mismatch.status_code == 409

    # A new key with omitted or explicit amount cannot over-refund past the remaining 0.
    assert shop.refund(paid["admin"], order_id).status_code == 400
    over = shop.refund(paid["admin"], order_id, amount="5.00")
    assert over.status_code == 400
    assert "0.00 USD" in over.json()["detail"]


def test_a_pending_refund_and_late_win_settle_across_transitions(shop, paid, monkeypatch):
    from app.services.payment.types import RefundStatus

    order_id = paid["order"]["id"]
    payment = paid["payment"]
    real_refund = StripePaymentProvider.create_refund

    def _pending_refund(self, **kwargs):
        refund = real_refund(self, **kwargs)
        refund.status = RefundStatus.PENDING
        return refund

    with monkeypatch.context() as mp:
        mp.setattr(StripePaymentProvider, "create_refund", _pending_refund)
        pending = shop.refund(paid["admin"], order_id, amount="19.99")
    assert pending.status_code == 200
    assert order_state(shop, order_id) == ("confirmed", "paid")

    # Partial lost dispute does not cover the charge by itself (pending refund is excluded).
    shop.webhook("charge.dispute.closed", _dispute(payment, "lost", amount=500))
    assert order_state(shop, order_id) == ("confirmed", "paid")

    # Late win clears the loss; order stays paid until the pending refund succeeds.
    shop.webhook("charge.dispute.funds_reinstated", _dispute(payment, "won", amount=500))
    assert order_state(shop, order_id) == ("confirmed", "paid")

    shop.webhook("refund.updated", {
        "id": pending.json()["id"], "object": "refund", "amount": 1999,
        "currency": "usd", "payment_intent": payment.payment_intent_id,
        "status": "succeeded", "failure_reason": None, "metadata": {},
    })
    assert order_state(shop, order_id) == ("confirmed", "refunded")


def test_cross_currency_or_malformed_amount_dispute_does_not_corrupt_ledger(
    shop, paid, caplog
):
    order_id = paid["order"]["id"]
    payment = paid["payment"]

    # Negative amount is ignored (stored as 0) and cross-currency dispute logs warning
    # without counting toward the USD payment's ledger totals.
    with caplog.at_level(logging.WARNING, logger="app.services.stripe_events"):
        bad_open = {
            "id": "du_jpy", "object": "dispute", "amount": -100, "currency": "jpy",
            "payment_intent": payment.payment_intent_id, "status": "needs_response",
        }
        assert shop.webhook("charge.dispute.created", bad_open).status_code == 200
    assert any("differs from payment" in r.getMessage() for r in caplog.records)

    # Update without a valid amount preserves the stored amount (0).
    no_amount_update = {
        "id": "du_jpy", "object": "dispute", "amount": None, "currency": "jpy",
        "payment_intent": payment.payment_intent_id, "status": "under_review",
    }
    assert shop.webhook("charge.dispute.updated", no_amount_update).status_code == 200

    # Update with non-3-char currency preserves JPY and updates amount when valid.
    bad_update = {
        "id": "du_jpy", "object": "dispute", "amount": 1999, "currency": "invalid",
        "payment_intent": payment.payment_intent_id, "status": "lost",
    }
    assert shop.webhook("charge.dispute.closed", bad_update).status_code == 200

    assert order_state(shop, order_id) == ("confirmed", "paid")
    shop.db.expire_all()
    stored = shop.db.query(PaymentDispute).filter_by(dispute_id="du_jpy").one()
    assert (stored.amount, stored.currency, stored.status) == (1999, "JPY", "lost")
    # Remaining USD refundable amount is still full 19.99 USD.
    full = shop.refund(paid["admin"], order_id)
    assert full.status_code == 200
    assert full.json()["amount"] == "19.99"


@pytest.mark.parametrize("bad_field,bad_value", [
    ("status", None), ("status", ""), ("id", None), ("id", ""), ("payment_intent", ""),
])
def test_a_dispute_event_without_an_id_or_status_changes_nothing(
    shop, paid, bad_field, bad_value
):
    obj = _dispute(paid["payment"], "needs_response")
    obj[bad_field] = bad_value

    response = shop.webhook("charge.dispute.created", obj)

    assert response.json() == {"status": "processed", "applied": False}
    assert _disputes(shop) == []
    assert shop.refund(paid["admin"], paid["order"]["id"], amount="1.00").status_code == 200


def test_disputed_payment_refused_by_provider_returns_409(shop, paid):
    order_id = paid["order"]["id"]
    payment_intent_id = paid["payment"].payment_intent_id
    from app.services.payment.stripe_provider import StripePaymentProvider

    StripePaymentProvider.open_dispute(payment_intent_id)
    try:
        refund = shop.refund(paid["admin"], order_id)
        assert refund.status_code == 409
        assert "disput" in refund.json()["detail"].lower()
    finally:
        StripePaymentProvider.close_dispute(payment_intent_id)


def test_disputed_payment_blocks_refund_when_order_and_payment_ids_differ(shop):
    product = shop.product(price="19.99", stock=4)
    buyer = shop.buyer()
    admin = shop.admin()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"], token=PAY_DECLINED).status_code == 422
    assert shop.pay(buyer, order["id"]).status_code == 200
    _declined, succeeded = shop.payments(order["id"])
    assert succeeded.id != order["id"]

    shop.webhook("charge.dispute.created", _dispute(succeeded, "needs_response"))

    refund = shop.refund(admin, order["id"])

    assert refund.status_code == 409, refund.text
    assert "disput" in refund.json()["detail"].lower()


def test_dispute_landing_during_refund_flags_refund_when_order_and_payment_ids_differ(
    shop, monkeypatch
):
    product = shop.product(price="19.99", stock=4)
    buyer = shop.buyer()
    admin = shop.admin()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"], token=PAY_DECLINED).status_code == 422
    assert shop.pay(buyer, order["id"]).status_code == 200
    _declined, succeeded = shop.payments(order["id"])
    assert succeeded.id != order["id"]

    real_create_refund = StripePaymentProvider.create_refund

    def _dispute_while_refunding(self, *args, **kwargs):
        shop.webhook("charge.dispute.created", _dispute(succeeded, "needs_response"))
        return real_create_refund(self, *args, **kwargs)

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _dispute_while_refunding)

    refund = shop.refund(admin, order["id"], amount="5.00")

    assert refund.status_code == 200, refund.text
    shop.db.expire_all()
    (refund_row,) = shop.db.query(PaymentRefund).filter_by(payment_id=succeeded.id).all()
    assert refund_row.requires_manual_review is True


def test_dispute_on_flagged_second_charge_does_not_block_or_flag_refund_of_paying_charge(shop):
    product = shop.product(price="19.99", stock=4)
    buyer = shop.buyer()
    admin = shop.admin()
    order = shop.order_of(buyer, product)
    assert shop.pay(buyer, order["id"], token=PAY_3DS).status_code == 200
    for payment in shop.payments(order["id"]):
        payment.created_at -= timedelta(minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES + 1)
    shop.db.commit()
    assert shop.pay(buyer, order["id"], token=PAY_3DS).status_code == 200
    first, second = shop.payments(order["id"])
    for payment in (first, second):
        StripePaymentProvider().confirm_payment_intent(
            payment.payment_intent_id, return_url="https://shop.test/return"
        )
    assert shop.intent_event("payment_intent.succeeded", first).status_code == 200
    assert shop.intent_event("payment_intent.succeeded", second).status_code == 200

    # Dispute lands on the flagged second charge, not the charge that paid the order.
    shop.webhook("charge.dispute.created", _dispute(second, "needs_response"))

    refund = shop.refund(admin, order["id"])

    assert refund.status_code == 200, refund.text
    assert order_state(shop, order["id"]) == ("confirmed", "refunded")
    assert payment_rows(shop, order["id"]) == [
        ("succeeded", 1999, 1999, "USD", False),
        ("succeeded", 1999, 0, "USD", True),
    ]
    shop.db.expire_all()
    (refund_row,) = shop.db.query(PaymentRefund).filter_by(payment_id=first.id).all()
    assert refund_row.requires_manual_review is False


def test_a_dispute_updated_to_zero_amount_overwrites_the_previous_amount(shop, paid):
    order_id = paid["order"]["id"]
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "needs_response", amount=1999))

    updated = shop.webhook(
        "charge.dispute.updated", _dispute(paid["payment"], "under_review", amount=0)
    )
    assert updated.json() == {"status": "processed", "applied": True, "requires_manual_review": True}

    closed = shop.webhook("charge.dispute.closed", _dispute(paid["payment"], "lost", amount=0))
    assert closed.json() == {"status": "processed", "applied": True}

    assert order_state(shop, order_id) == ("confirmed", "paid")
    shop.db.expire_all()
    assert shop.db.query(PaymentDispute).filter_by(dispute_id="du_test_1").one().amount == 0
    assert shop.refund(paid["admin"], order_id).status_code == 200


def test_a_dispute_moving_from_an_unranked_status_to_an_inquiry_status_is_applied(shop, paid):
    shop.webhook("charge.dispute.created", _dispute(paid["payment"], "new_open_status"))

    response = shop.webhook(
        "charge.dispute.updated", _dispute(paid["payment"], "warning_needs_response")
    )

    assert response.json() == {"status": "processed", "applied": True, "requires_manual_review": True}
    assert _disputes(shop) == [("du_test_1", "warning_needs_response", False)]


def test_a_dispute_update_with_the_same_status_updates_amount_and_evidence(shop, paid):
    order_id = paid["order"]["id"]
    initial = _dispute(paid["payment"], "needs_response", amount=1000)
    initial["evidence_details"] = {
        "due_by": 1_795_000_000,
        "has_evidence": False,
        "past_due": False,
        "submission_count": 0,
        "submission_method": "not_submitted",
    }
    shop.webhook("charge.dispute.created", initial)

    updated = _dispute(paid["payment"], "needs_response", amount=1500)
    updated["evidence_details"] = {
        "due_by": 1_795_100_000,
        "has_evidence": True,
        "past_due": False,
        "submission_count": 1,
        "submission_method": "manual",
    }
    response = shop.webhook("charge.dispute.updated", updated)

    assert response.json() == {"status": "processed", "applied": True, "requires_manual_review": True}
    payments = shop.client.get(f"/api/v1/orders/{order_id}/payments", headers=paid["admin"])
    assert payments.status_code == 200
    (dispute_view,) = payments.json()["items"][0]["disputes"]
    assert dispute_view["amount"] == "15.00"
    assert dispute_view["evidence"] == {
        "due_by": "2026-11-19T14:53:20Z",
        "has_evidence": True,
        "past_due": False,
        "submission_count": 1,
        "submission_method": "manual",
    }
