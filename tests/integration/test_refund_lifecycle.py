"""
A refund after it was requested (app/api/v1/orders.py: refund_payment and
the refund.* / charge.refunded webhook events). Stripe documents that card
refunds can complete asynchronously (https://docs.stripe.com/testing,
"Refunds"): pm_card_pendingRefund starts pending and later succeeds
(refund.updated), pm_card_refundFail starts succeeded and later fails
(refund.failed). Refunds can also be made outside the app (the Stripe
Dashboard), which Stripe reports with refund.created.

- A pending refund is not reported as completed: the order stays paid
  until the refunds that have succeeded cover the charge.
- A refund that fails or is canceled after it was recorded is taken back
  out of amount_refunded, the order is no longer refunded, and the refund
  is flagged for manual review: the customer did not get that money.
- A refund made outside the app is recorded like one made through it; a
  refund reported twice (by /refund and by its webhook, in either order)
  is counted once.
"""
import uuid

import pytest
from payment_support import (
    Outbox,
    Shop,
    order_state,
    payment_rows,
    reset_provider,
)

from app.models.payment import Payment, WebhookEvent
from app.models.payment_ledger import PaymentRefund
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import Refund, RefundStatus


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
    return {"order": order, "admin": shop.admin(), "payment": shop.payments(order["id"])[0]}


def _refunds_start(monkeypatch, status):
    """The provider answers every refund with `status`, as Stripe does for
    pm_card_pendingRefund (pending)."""
    real_refund = StripePaymentProvider.create_refund

    def _refund(self, **kwargs):
        refund = real_refund(self, **kwargs)
        refund.status = status
        return refund

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _refund)


def _refund_object(payment, refund_id, amount, status, failure_reason=None):
    return {"id": refund_id, "object": "refund", "amount": amount,
            "currency": payment.currency.lower(), "payment_intent": payment.payment_intent_id,
            "charge": f"ch_{uuid.uuid4().hex[:24]}", "status": status,
            "failure_reason": failure_reason, "metadata": {}}


def _ledger(shop, order_id):
    shop.db.expire_all()
    payment_ids = [p.id for p in shop.payments(order_id)]
    return [(r.refund_id[:3], r.amount, r.status, r.source, r.requires_manual_review)
            for r in shop.db.query(PaymentRefund)
            .filter(PaymentRefund.payment_id.in_(payment_ids)).order_by(PaymentRefund.id)]


# -- Pending, then succeeded -----------------------------------------------------

def test_a_pending_refund_is_not_reported_as_completed(shop, paid, monkeypatch):
    # The order used to be marked refunded as soon as the refund was
    # created, whatever its status: a pending refund that later failed
    # left a "refunded" order whose customer never got the money.
    _refunds_start(monkeypatch, RefundStatus.PENDING)
    order_id = paid["order"]["id"]

    response = shop.refund(paid["admin"], order_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["payment_status"], body["amount"]) == ("pending", "paid", "19.99")
    assert order_state(shop, order_id) == ("confirmed", "paid")
    # Reserved: Stripe will not refund the same money twice, nor will we.
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]
    assert shop.refund(paid["admin"], order_id, amount="0.01").status_code == 400

    refund_id = body["id"]
    done = shop.webhook("refund.updated",
                        _refund_object(paid["payment"], refund_id, 1999, "succeeded"))

    assert done.status_code == 200, done.text
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 1999, "succeeded", "admin", False)]


@pytest.mark.parametrize("stripe_status,counted", [("canceled", 0), ("requires_action", 1999)])
def test_a_refund_stripe_answers_with_a_status_outside_the_folded_three_is_recorded_as_such(
    shop, paid, monkeypatch, stripe_status, counted
):
    # The live provider folds canceled and requires_action into PENDING; the
    # refund used to be recorded as pending, so a canceled one was counted as
    # money on its way back and the charge could not be refunded again.
    real_refund = StripePaymentProvider.create_refund

    def _refund(self, **kwargs):
        refund = real_refund(self, **kwargs)
        refund.status, refund.provider_status = RefundStatus.PENDING, stripe_status
        return refund

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _refund)
    order_id = paid["order"]["id"]

    response = shop.refund(paid["admin"], order_id)

    assert response.status_code == 200, response.text
    assert (response.json()["status"], response.json()["payment_status"]) == (stripe_status, "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, counted, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 1999, stripe_status, "admin", False)]


def test_a_partial_refund_completing_does_not_refund_the_order(shop, paid, monkeypatch):
    _refunds_start(monkeypatch, RefundStatus.PENDING)
    order_id = paid["order"]["id"]
    refund_id = shop.refund(paid["admin"], order_id, amount="5.00").json()["id"]

    shop.webhook("refund.updated", _refund_object(paid["payment"], refund_id, 500, "succeeded"))

    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 500, "USD", False)]


@pytest.mark.parametrize("refund_id,status", [("re_x", None), (None, "succeeded")])
def test_a_refund_event_missing_its_id_or_status_changes_nothing(shop, paid, monkeypatch,
                                                                  refund_id, status):
    # Refund.status is nullable in Stripe's API reference.
    _refunds_start(monkeypatch, RefundStatus.PENDING)
    order_id = paid["order"]["id"]
    recorded = shop.refund(paid["admin"], order_id).json()["id"]
    obj = _refund_object(paid["payment"], refund_id and recorded, 1999, status)

    response = shop.webhook("refund.updated", obj)

    assert response.status_code == 200
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert _ledger(shop, order_id) == [("re_", 1999, "pending", "admin", False)]


# -- Succeeded, then failed --------------------------------------------------------

@pytest.mark.parametrize("event_type,status", [
    ("refund.failed", "failed"),
    ("refund.updated", "failed"),
    ("refund.updated", "canceled"),
])
def test_a_refund_that_fails_after_it_was_recorded_is_undone_and_flagged(
    shop, paid, outbox, event_type, status
):
    # pm_card_refundFail: the refund is created succeeded and fails later.
    # The order stayed "refunded" while the customer got nothing back.
    order_id = paid["order"]["id"]
    refund = shop.refund(paid["admin"], order_id).json()
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    outbox.take()

    response = shop.webhook(event_type, _refund_object(
        paid["payment"], refund["id"], 1999, status, failure_reason="expired_or_canceled_card"))

    assert response.status_code == 200, response.text
    assert response.json()["requires_manual_review"] is True
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 1999, status, "admin", True)]
    # The charge can be refunded again. At Stripe a failed refund's amount
    # goes back to the balance and is refundable again; the mock provider
    # does not model refund failures, so its record is corrected here.
    StripePaymentProvider._intents_by_id[paid["payment"].payment_intent_id].amount_refunded = 0
    assert shop.refund(paid["admin"], order_id, amount="1.00").status_code == 200
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 100, "USD", False)]


def test_a_failed_refund_stays_failed_whatever_arrives_after_it(shop, paid):
    order_id = paid["order"]["id"]
    refund = shop.refund(paid["admin"], order_id, amount="5.00").json()
    failed = _refund_object(paid["payment"], refund["id"], 500, "failed")
    assert shop.webhook("refund.failed", failed).status_code == 200

    for late in ("refund.updated", "refund.created"):
        response = shop.webhook(late, _refund_object(
            paid["payment"], refund["id"], 500, "succeeded"))
        assert response.status_code == 200

    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 500, "failed", "admin", True)]
    assert shop.webhook("refund.failed", failed).status_code == 200
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]


# -- Refunds made outside the app -------------------------------------------------

def test_a_refund_made_in_the_dashboard_is_recorded(shop, paid):
    # It was never seen: amount_refunded stayed 0 and the order "paid"
    # for money already returned.
    order_id = paid["order"]["id"]

    partial = shop.webhook("refund.created", _refund_object(
        paid["payment"], "re_dashboard_1", 700, "succeeded"))
    assert partial.status_code == 200, partial.text
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 700, "USD", False)]
    assert order_state(shop, order_id) == ("confirmed", "paid")

    rest = shop.webhook("refund.created", _refund_object(
        paid["payment"], "re_dashboard_2", 1299, "succeeded"))
    assert rest.status_code == 200
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert _ledger(shop, order_id) == [
        ("re_", 700, "succeeded", "provider", False),
        ("re_", 1299, "succeeded", "provider", False),
    ]


def test_our_own_refund_reported_by_its_webhook_is_counted_once(shop, paid):
    order_id = paid["order"]["id"]
    refund = shop.refund(paid["admin"], order_id, amount="5.00").json()

    for event_type in ("refund.created", "refund.updated", "charge.refunded"):
        obj = _refund_object(paid["payment"], refund["id"], 500, "succeeded")
        if event_type == "charge.refunded":
            obj = {"id": "ch_x", "object": "charge", "payment_intent": paid["payment"].payment_intent_id,
                   "amount": 1999, "amount_refunded": 500, "refunded": False, "currency": "usd",
                   "refunds": {"object": "list", "data": [obj]}}
        assert shop.webhook(event_type, obj).status_code == 200

    assert payment_rows(shop, order_id) == [("succeeded", 1999, 500, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 500, "succeeded", "admin", False)]


def test_a_refund_webhook_that_overtakes_the_refund_request_is_counted_once(
    shop, paid, monkeypatch
):
    # refund.created arrives while /refund is still waiting for the
    # provider's answer: the webhook records the refund first, and /refund
    # then finds it recorded instead of adding it again.
    order_id = paid["order"]["id"]
    real_refund = StripePaymentProvider.create_refund
    early = []

    def _webhook_first(self, **kwargs):
        refund = real_refund(self, **kwargs)
        early.append(shop.webhook("refund.created", _refund_object(
            paid["payment"], refund.id, refund.amount, "succeeded")))
        return refund

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _webhook_first)

    response = shop.refund(paid["admin"], order_id)

    assert early[0].status_code == 200, early[0].text
    assert response.status_code == 200, response.text
    assert response.json()["payment_status"] == "refunded"
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]
    # The webhook recorded it first as "provider"; /refund made it, so it ends as "admin".
    assert _ledger(shop, order_id) == [("re_", 1999, "succeeded", "admin", False)]
    assert order_state(shop, order_id) == ("confirmed", "refunded")


def test_charge_refunded_without_its_refund_list_changes_nothing(shop, paid):
    # Current API versions do not include Charge.refunds in the event
    # (Stripe: "Listen to refund.created for information about the
    # refund"); the cumulative amount alone says nothing about which refund
    # it is or whether it will succeed.
    order_id = paid["order"]["id"]
    obj = {"id": "ch_x", "object": "charge", "payment_intent": paid["payment"].payment_intent_id,
           "amount": 1999, "amount_refunded": 500, "refunded": False, "currency": "usd"}

    response = shop.webhook("charge.refunded", obj)

    assert response.status_code == 200
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]


def test_refund_events_for_a_charge_this_app_did_not_make_are_acknowledged(shop, paid):
    obj = {"id": "re_elsewhere", "object": "refund", "amount": 100, "currency": "usd",
           "payment_intent": "pi_not_ours", "status": "succeeded"}

    response = shop.webhook("refund.created", obj)

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": False}
    assert payment_rows(shop, paid["order"]["id"]) == [("succeeded", 1999, 0, "USD", False)]


def test_a_refund_of_a_flagged_second_charge_leaves_the_order_alone(shop, paid):
    # A charge flagged for manual review (here: a success reported for an
    # attempt after another one paid the order) is refunded by whoever
    # reconciles it, typically in the Dashboard. Its refund is recorded on
    # that charge; the order, paid by the other one, stays paid.
    order_id = paid["order"]["id"]
    second = shop.payments(order_id)[0]

    flagged = Payment(order_id=order_id, provider="stripe", payment_intent_id="pi_second_charge",
                      idempotency_key=uuid.uuid4().hex, amount=1999, currency="USD",
                      status="succeeded", requires_manual_review=True)
    shop.db.add(flagged)
    shop.db.commit()

    response = shop.webhook("refund.created", _refund_object(flagged, "re_second", 1999, "succeeded"))

    assert response.status_code == 200
    assert payment_rows(shop, order_id) == [
        ("succeeded", 1999, 0, "USD", False), ("succeeded", 1999, 1999, "USD", True)]
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert second.amount_refunded == 0


def test_an_admin_refund_of_a_flagged_second_charge_keeps_it_apart_from_the_paying_one(
    shop, paid
):
    # The admin route used to clear the flag once the second charge was fully
    # refunded. The charge then looked like the one that paid the order: its
    # refund's webhook marked the paid order refunded, and the order's own
    # /refund picked it (the newest unflagged success), so the charge that
    # really paid the order could no longer be refunded.
    from app.services.payment.types import PaymentIntent, PaymentIntentStatus

    order_id = paid["order"]["id"]
    flagged = Payment(order_id=order_id, provider="stripe", payment_intent_id="pi_second_charge",
                      idempotency_key=uuid.uuid4().hex, amount=1999, currency="USD",
                      status="succeeded", requires_manual_review=True)
    shop.db.add(flagged)
    shop.db.commit()
    StripePaymentProvider._intents_by_id["pi_second_charge"] = PaymentIntent(
        id="pi_second_charge", amount=1999, currency="USD",
        status=PaymentIntentStatus.SUCCEEDED, client_secret="pi_second_charge_secret")

    admin_refund = shop.client.post(f"/api/v1/admin/payments/{flagged.id}/refund",
                                    headers={**paid["admin"], "Idempotency-Key": "second-charge-1"})
    assert admin_refund.status_code == 200, admin_refund.text
    reported = shop.webhook("refund.updated",
                            _refund_object(flagged, admin_refund.json()["id"], 1999, "succeeded"))
    assert reported.status_code == 200, reported.text

    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [
        ("succeeded", 1999, 0, "USD", False), ("succeeded", 1999, 1999, "USD", True)]
    listed = shop.client.get(f"/api/v1/orders/{order_id}/payments", headers=paid["admin"])
    assert [p["requires_manual_review"] for p in listed.json()["items"]] == [False, False]

    order_refund = shop.refund(paid["admin"], order_id)

    assert order_refund.status_code == 200, order_refund.text
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert payment_rows(shop, order_id) == [
        ("succeeded", 1999, 1999, "USD", False), ("succeeded", 1999, 1999, "USD", True)]


# -- Odd reports ---------------------------------------------------------------------

def test_a_refund_first_seen_as_failed_is_recorded_but_not_counted(shop, paid):
    # refund.failed for a Dashboard refund whose refund.created never came
    # (or came later): kept for the record, no money counted as returned.
    order_id = paid["order"]["id"]

    response = shop.webhook("refund.failed", _refund_object(
        paid["payment"], "re_never_seen", 500, "failed", failure_reason="declined"))

    assert response.status_code == 200
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 500, "failed", "provider", False)]
    assert order_state(shop, order_id) == ("confirmed", "paid")


def test_a_refund_event_with_an_expanded_payment_intent_is_matched(shop, paid):
    obj = _refund_object(paid["payment"], "re_expanded", 300, "succeeded")
    obj["payment_intent"] = {"id": paid["payment"].payment_intent_id, "object": "payment_intent"}

    shop.webhook("refund.created", obj)

    assert payment_rows(shop, paid["order"]["id"]) == [("succeeded", 1999, 300, "USD", False)]


@pytest.mark.parametrize("amount", [None, 0, -5, "500", True])
def test_an_unknown_refund_without_a_usable_amount_is_not_recorded(shop, paid, amount):
    obj = _refund_object(paid["payment"], "re_no_amount", amount, "succeeded")

    response = shop.webhook("refund.created", obj)

    assert response.status_code == 200
    assert payment_rows(shop, paid["order"]["id"]) == [("succeeded", 1999, 0, "USD", False)]
    assert _ledger(shop, paid["order"]["id"]) == []


# -- More than is left to refund -------------------------------------------------

def test_a_refund_of_more_than_is_left_is_the_providers_400(shop, paid):
    # The route does not compare the amount with what is left: a replay of
    # the refund that took the rest (same Idempotency-Key) must answer that
    # refund, and only the provider knows the key. The provider refuses an
    # amount over what is left as invalid, a 400, and nothing is recorded.
    order_id = paid["order"]["id"]
    assert shop.refund(paid["admin"], order_id, amount="12.64").status_code == 200

    response = shop.refund(paid["admin"], order_id, amount="7.36")

    assert response.status_code == 400, response.text
    assert "exceeds the refundable amount" in response.json()["detail"]
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1264, "USD", False)]


def test_a_replay_of_the_refund_that_took_the_rest_answers_that_refund(shop, paid, monkeypatch):
    # Pending, so the order stays paid and the replay reaches the refund.
    _refunds_start(monkeypatch, RefundStatus.PENDING)
    order_id = paid["order"]["id"]
    key = uuid.uuid4().hex
    first = shop.refund(paid["admin"], order_id, key=key)

    replay = shop.refund(paid["admin"], order_id, key=key)

    assert (first.status_code, replay.status_code) == (200, 200), replay.text
    assert replay.json()["id"] == first.json()["id"]
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]


def test_a_succeeded_refund_ignores_stale_non_final_status_and_applies_later_failure(shop, paid):
    order_id = paid["order"]["id"]
    refund = shop.refund(paid["admin"], order_id).json()
    assert order_state(shop, order_id) == ("confirmed", "refunded")

    # Stripe sends out-of-order non-final statuses (requires_action, pending)
    # after succeeded: they must be ignored, leaving order refunded.
    req_act = _refund_object(paid["payment"], refund["id"], 1999, "requires_action")
    shop.webhook("refund.updated", req_act)
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]

    # A subsequent failure (e.g. bank return) is final and must apply:
    failed = _refund_object(paid["payment"], refund["id"], 1999, "failed", failure_reason="return")
    shop.webhook("refund.updated", failed)
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 0, "USD", False)]


def test_stale_pending_event_after_succeeded_leaves_order_refunded(shop, paid):
    order_id = paid["order"]["id"]
    refund = shop.refund(paid["admin"], order_id).json()
    assert order_state(shop, order_id) == ("confirmed", "refunded")

    stale_pending = _refund_object(paid["payment"], refund["id"], 1999, "pending")
    shop.webhook("refund.created", stale_pending)
    assert order_state(shop, order_id) == ("confirmed", "refunded")
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 1999, "USD", False)]


def test_a_provider_refusal_at_exact_refundable_amount_uses_generic_message(shop, paid):
    """When the provider refuses a refund whose amount equals our recorded refundable
    balance (e.g. an unsynced external partial refund), the detail must not claim
    the amount exceeded the refundable balance."""
    order_id = paid["order"]["id"]
    payment = paid["payment"]
    # An external partial refund happened at the provider before its webhook arrived.
    StripePaymentProvider().create_refund(
        payment_intent_id=payment.payment_intent_id, amount=500, idempotency_key="ext-partial"
    )

    response = shop.refund(paid["admin"], order_id, amount="19.99")

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == (
        "The refund could not be processed: the payment provider refused it"
    )


def test_refund_reconciles_canceled_recorded_refund_via_provider_status(shop, paid, monkeypatch):
    """When another recorded refund is reported with provider_status='canceled' while its
    folded status is PENDING, a new /refund call must undo its reserved amount and flag it."""
    order_id = paid["order"]["id"]
    with monkeypatch.context() as mp:
        _refunds_start(mp, RefundStatus.PENDING)
        pending = shop.refund(paid["admin"], order_id, amount="5.00")
    assert pending.status_code == 200
    pending_id = pending.json()["id"]

    real_list_refunds = StripePaymentProvider.list_refunds

    def _list_with_canceled_provider_status(self, payment_intent_id):
        refunds = real_list_refunds(self, payment_intent_id)
        for item in refunds:
            if item.id == pending_id:
                item.status = RefundStatus.PENDING
                item.provider_status = "canceled"
        return refunds

    monkeypatch.setattr(
        StripePaymentProvider, "list_refunds", _list_with_canceled_provider_status
    )

    second = shop.refund(paid["admin"], order_id, amount="4.00")

    assert second.status_code == 200, second.text
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 400, "USD", False)]
    assert _ledger(shop, order_id) == [
        ("re_", 500, "canceled", "admin", True),
        ("re_", 400, "succeeded", "admin", False),
    ]


def test_refund_does_not_record_unrecorded_failed_provider_refunds(shop, paid, monkeypatch):
    """An external failed refund never recorded locally took nothing from amount_refunded
    and must not be inserted into PaymentRefund during a subsequent /refund call."""
    order_id = paid["order"]["id"]
    payment = paid["payment"]
    real_list_refunds = StripePaymentProvider.list_refunds

    def _list_with_external_failed(self, payment_intent_id):
        return [
            Refund(
                id="re_unrecorded_failed",
                payment_intent=payment.payment_intent_id,
                amount=700,
                currency="USD",
                status=RefundStatus.FAILED,
                provider_status="failed",
            ),
            *real_list_refunds(self, payment_intent_id),
        ]

    monkeypatch.setattr(StripePaymentProvider, "list_refunds", _list_with_external_failed)

    response = shop.refund(paid["admin"], order_id, amount="5.00")

    assert response.status_code == 200, response.text
    assert payment_rows(shop, order_id) == [("succeeded", 1999, 500, "USD", False)]
    assert _ledger(shop, order_id) == [("re_", 500, "succeeded", "admin", False)]


@pytest.mark.parametrize("use_recorded_id,status", [(True, None), (False, "succeeded")])
def test_a_pending_refund_event_missing_its_id_or_status_is_processed_without_failing(
    shop, paid, monkeypatch, use_recorded_id, status
):
    """Missing id or nullable status on a pending refund must be ignored cleanly rather than hitting a DB NOT NULL error."""
    _refunds_start(monkeypatch, RefundStatus.PENDING)
    order_id = paid["order"]["id"]
    recorded_id = shop.refund(paid["admin"], order_id).json()["id"]
    event_id = f"evt_{uuid.uuid4().hex[:24]}"
    obj = _refund_object(
        paid["payment"], recorded_id if use_recorded_id else None, 1999, status
    )

    response = shop.webhook("refund.updated", obj, event_id=event_id)

    assert response.status_code == 200
    assert response.json() == {"status": "processed", "applied": True}
    shop.db.expire_all()
    assert shop.db.query(WebhookEvent).filter_by(event_id=event_id).one().status == "processed"
    assert order_state(shop, order_id) == ("confirmed", "paid")
    assert _ledger(shop, order_id) == [("re_", 1999, "pending", "admin", False)]
