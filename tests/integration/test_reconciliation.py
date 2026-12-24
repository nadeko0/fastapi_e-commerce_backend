"""
The daily payment reconciliation (app/services/reconciliation.py), on the
in-process mock provider: every kind of difference between our payment
records and the provider's, no difference, idempotent re-runs, resolution, a
provider error for one payment, the window's boundaries, and the Celery task
and its beat entry.

Payments are made through the real HTTP API where that is how they come to
be (pay, refund) and then made to disagree with the provider the ways reality
makes them disagree: a webhook that never arrived, a refund made at the
provider, a row changed by hand.
"""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from celery.schedules import crontab
from freezegun import freeze_time
from payment_support import PAY_OK, Shop, reset_provider

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.models.payment import Payment
from app.models.payment_discrepancy import (
    KIND_AMOUNT,
    KIND_CURRENCY,
    KIND_DISPUTE_PAST_DUE,
    KIND_PAYMENT_MISSING,
    KIND_REFUND_AMOUNT,
    KIND_REFUND_NOT_RECORDED,
    KIND_REFUND_STATUS,
    KIND_REFUND_UNKNOWN,
    KIND_REFUNDED_TOTAL,
    KIND_STATUS,
    PaymentDiscrepancy,
)
from app.models.payment_ledger import PaymentDispute, PaymentRefund
from app.services.payment.exceptions import CardError, PaymentProviderTimeoutError
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.reconciliation import reconcile_payments

PENDING_REFUND_CARD = "pm_card_pendingRefund"


@pytest.fixture(autouse=True)
def _clean_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def shop(client, db_session):
    return Shop(client, db_session)


@pytest.fixture
def provider():
    return StripePaymentProvider()


def _later():
    """A moment well after anything made in the test, past the minimum age."""
    return utc_now() + timedelta(hours=2)


def run(db, provider, **kwargs):
    kwargs.setdefault("now", _later())
    result = reconcile_payments(db, provider, **kwargs)
    db.expire_all()
    return result


def paid(shop, token=PAY_OK, price="25.00"):
    """A paid order and its payment."""
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price=price))
    response = shop.pay(buyer, order["id"], token=token)
    assert response.status_code == 200, response.text
    (payment,) = shop.payments(order["id"])
    assert payment.status == "succeeded"
    return order, payment


def rows(db, include_resolved=False):
    query = db.query(PaymentDiscrepancy).order_by(PaymentDiscrepancy.id)
    if not include_resolved:
        query = query.filter(PaymentDiscrepancy.resolved_at.is_(None))
    return query.all()


def found(db):
    """The open differences as (kind, subject, ours, theirs)."""
    return sorted((d.kind, d.subject, d.ours, d.theirs) for d in rows(db))


# -- no difference -----------------------------------------------------------------------

def test_a_payment_that_agrees_with_the_provider_is_not_reported(shop, provider):
    paid(shop)

    result = run(shop.db, provider)

    assert (result.checked, result.opened, result.errors) == (1, 0, 0)
    assert rows(shop.db, include_resolved=True) == []


def test_a_refunded_payment_that_agrees_is_not_reported(shop, provider):
    order, payment = paid(shop)
    admin = shop.admin()
    assert shop.refund(admin, order["id"], amount="10.00").status_code == 200
    assert shop.refund(admin, order["id"]).status_code == 200

    result = run(shop.db, provider)

    assert (result.checked, result.opened) == (1, 0)
    assert rows(shop.db, include_resolved=True) == []


def test_a_failed_and_a_declined_attempt_agree_with_a_waiting_intent(shop, provider):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    assert shop.pay(buyer, order["id"], token="pm_card_visa_chargeDeclined").status_code == 422

    result = run(shop.db, provider)

    assert (result.checked, result.opened) == (1, 0)


# -- each kind of difference -------------------------------------------------------------

def test_a_payment_the_provider_does_not_know(shop, provider):
    _, payment = paid(shop)
    reset_provider()

    run(shop.db, provider)

    assert found(shop.db) == [(KIND_PAYMENT_MISSING, "", payment.payment_intent_id, None)]


# Every Payment.status but succeeded. ("canceled" is never written, and
# ck_payment_attempt_status refuses it; compare() with it is covered in
# tests/unit/test_reconciliation_compare.py.)
@pytest.mark.parametrize("ours", ["processing", "requires_action", "unknown", "failed"])
def test_a_succeeded_payment_we_never_heard_about(shop, provider, ours):
    # The lost webhook: the provider took the money, we still say otherwise.
    _, payment = paid(shop)
    payment.status = ours
    shop.db.commit()

    run(shop.db, provider)

    assert found(shop.db) == [(KIND_STATUS, "", ours, "succeeded")]


def test_a_success_we_recorded_that_the_provider_never_had(shop, provider):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price="25.00"))
    intent = provider.create_payment_intent(
        amount=2500, currency="USD", idempotency_key=uuid.uuid4().hex,
        payment_method=PAY_OK)
    payment = _direct_payment(shop.db, order["id"], intent.id, status="succeeded")

    run(shop.db, provider)

    assert (KIND_STATUS, "", "succeeded", "requires_confirmation") in found(shop.db)
    assert payment.id


def test_a_different_amount(shop, provider):
    _, payment = paid(shop, price="25.00")
    payment.amount = 2600
    shop.db.commit()

    run(shop.db, provider)

    assert found(shop.db) == [(KIND_AMOUNT, "", "2600", "2500")]


def test_a_different_currency(shop, provider):
    _, payment = paid(shop)
    payment.currency = "EUR"
    shop.db.commit()

    run(shop.db, provider)

    assert found(shop.db) == [(KIND_CURRENCY, "", "EUR", "USD")]


def test_the_amount_of_an_unpaid_intent_is_what_it_asks_for(shop, provider):
    # Not succeeded: there is no amount received yet to compare with.
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price="25.00"))
    # With its payment method, as /pay creates every intent (the token is
    # required): Stripe then holds it in requires_confirmation.
    intent = provider.create_payment_intent(
        amount=2500, currency="USD", idempotency_key=uuid.uuid4().hex, payment_method=PAY_OK)
    _direct_payment(shop.db, order["id"], intent.id, status="processing")

    run(shop.db, provider)

    assert found(shop.db) == []


def test_a_refund_made_at_the_provider_that_we_never_heard_about(shop, provider):
    # The Dashboard refund while the webhook endpoint was down.
    _, payment = paid(shop)
    refund = provider.create_refund(payment_intent_id=payment.payment_intent_id, amount=1000)

    run(shop.db, provider)

    assert found(shop.db) == [
        (KIND_REFUND_NOT_RECORDED, refund.id, None, "succeeded 1000"),
        (KIND_REFUNDED_TOTAL, "", "0", "1000"),
    ]


def test_a_refund_we_recorded_that_the_provider_does_not_have(shop, provider):
    _, payment = paid(shop)
    shop.db.add(PaymentRefund(
        payment_id=payment.id, refund_id="re_invented", amount=700, currency="USD",
        status="succeeded", source="admin"))
    payment.amount_refunded = 700
    shop.db.commit()

    run(shop.db, provider)

    assert found(shop.db) == [
        (KIND_REFUND_UNKNOWN, "re_invented", "succeeded 700", None),
        (KIND_REFUNDED_TOTAL, "", "700", "0"),
    ]


def test_a_refunded_total_that_does_not_add_up(shop, provider):
    order, payment = paid(shop)
    assert shop.refund(shop.admin(), order["id"], amount="10.00").status_code == 200
    payment.amount_refunded = 400
    shop.db.commit()

    run(shop.db, provider)

    assert found(shop.db) == [(KIND_REFUNDED_TOTAL, "", "400", "1000")]


def test_a_refund_whose_status_moved_on_without_us(shop, provider):
    order, payment = paid(shop, token=PENDING_REFUND_CARD)
    assert shop.refund(shop.admin(), order["id"], amount="10.00").status_code == 200
    (refund,) = payment.refunds
    assert refund.status == "pending"
    # Stripe finishes it; the refund.updated webhook is lost.
    StripePaymentProvider.settle_refund(refund.refund_id)

    run(shop.db, provider)

    assert found(shop.db) == [(KIND_REFUND_STATUS, refund.refund_id, "pending", "succeeded")]


def test_a_refund_that_failed_at_the_provider_leaves_the_total_to_the_others(shop, provider):
    order, payment = paid(shop, token="pm_card_refundFail")
    assert shop.refund(shop.admin(), order["id"]).status_code == 200
    (refund,) = payment.refunds
    StripePaymentProvider.settle_refund(refund.refund_id)  # refund.failed, lost

    run(shop.db, provider)

    # Their total is 0 (a failed refund returned nothing), ours still 2500.
    assert found(shop.db) == [
        (KIND_REFUND_STATUS, refund.refund_id, "succeeded", "failed"),
        (KIND_REFUNDED_TOTAL, "", "2500", "0"),
    ]


def test_a_refund_with_another_amount(shop, provider):
    order, payment = paid(shop)
    assert shop.refund(shop.admin(), order["id"], amount="10.00").status_code == 200
    (refund,) = payment.refunds
    refund.amount = 900
    payment.amount_refunded = 900
    shop.db.commit()

    run(shop.db, provider)

    assert found(shop.db) == [
        (KIND_REFUND_AMOUNT, refund.refund_id, "900", "1000"),
        (KIND_REFUNDED_TOTAL, "", "900", "1000"),
    ]


def test_several_differences_of_one_payment_are_all_reported(shop, provider):
    _, payment = paid(shop)
    payment.status = "processing"
    payment.amount = 2700
    payment.currency = "GBP"
    shop.db.commit()

    run(shop.db, provider)

    assert {d.kind for d in rows(shop.db)} == {KIND_STATUS, KIND_AMOUNT, KIND_CURRENCY}


def test_a_payment_is_not_flagged_for_manual_review_so_it_can_still_be_refunded(shop, provider):
    # requires_manual_review means "this charge did not pay the order" and
    # /refund passes such a payment over; a difference must not do that.
    order, payment = paid(shop)
    payment.status = "processing"
    shop.db.commit()
    run(shop.db, provider)
    assert rows(shop.db)

    assert shop.payments(order["id"])[0].requires_manual_review is False


# -- idempotence and resolution ----------------------------------------------------------

def test_running_twice_records_a_difference_once(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()
    first_run = utc_now() + timedelta(hours=2)

    first = run(shop.db, provider, now=first_run)
    second = run(shop.db, provider, now=first_run + timedelta(days=1))

    assert (first.opened, second.opened, second.resolved) == (1, 0, 0)
    (row,) = rows(shop.db, include_resolved=True)
    assert row.detected_at == first_run
    assert row.last_seen_at == first_run + timedelta(days=1)


def test_a_difference_that_changes_while_open_is_updated_not_duplicated(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()
    run(shop.db, provider)

    payment.amount = 2800
    shop.db.commit()
    result = run(shop.db, provider)

    assert result.opened == 0
    assert found(shop.db) == [(KIND_AMOUNT, "", "2800", "2500")]


def test_a_difference_that_goes_away_is_marked_resolved(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()
    run(shop.db, provider)
    resolved_at = utc_now() + timedelta(days=1)

    payment.amount = 2500
    shop.db.commit()
    result = run(shop.db, provider, now=resolved_at)

    assert (result.opened, result.resolved) == (0, 1)
    assert rows(shop.db) == []
    (row,) = rows(shop.db, include_resolved=True)
    assert row.resolved_at == resolved_at

    # Resolved stays resolved while it stays gone.
    again = run(shop.db, provider, now=resolved_at + timedelta(days=1))
    assert (again.opened, again.resolved) == (0, 0)
    (row,) = rows(shop.db, include_resolved=True)
    assert row.resolved_at == resolved_at


def test_a_difference_that_comes_back_reopens_its_row(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()
    run(shop.db, provider)
    payment.amount = 2500
    shop.db.commit()
    run(shop.db, provider)
    back_at = utc_now() + timedelta(days=3)

    payment.amount = 2600
    shop.db.commit()
    result = run(shop.db, provider, now=back_at)

    assert result.opened == 1
    (row,) = rows(shop.db, include_resolved=True)
    assert (row.resolved_at, row.detected_at) == (None, back_at)


# -- provider errors ---------------------------------------------------------------------

class FlakyProvider(StripePaymentProvider):
    """The mock, failing for the intents it is told to."""

    def __init__(self, fail_retrieve=(), fail_list=(), error=None):
        self.fail_retrieve = set(fail_retrieve)
        self.fail_list = set(fail_list)
        self.error = error or PaymentProviderTimeoutError()
        self.calls = []

    def retrieve_payment_intent(self, payment_intent_id):
        self.calls.append(payment_intent_id)
        if payment_intent_id in self.fail_retrieve:
            raise self.error
        return super().retrieve_payment_intent(payment_intent_id)

    def list_refunds(self, payment_intent_id):
        if payment_intent_id in self.fail_list:
            raise self.error
        return super().list_refunds(payment_intent_id)


def _three_payments(shop):
    return [paid(shop)[1] for _ in range(3)]


@pytest.mark.parametrize("where", ["retrieve", "list"])
def test_an_error_for_one_payment_does_not_stop_the_run(shop, where):
    first, second, third = _three_payments(shop)
    bad = {second.payment_intent_id}
    flaky = FlakyProvider(**{f"fail_{'retrieve' if where == 'retrieve' else 'list'}": bad})
    for payment in (first, second, third):
        payment.amount = 2600
    shop.db.commit()

    result = run(shop.db, flaky)

    assert (result.checked, result.errors, result.aborted) == (2, 1, False)
    assert result.error_payment_ids == [second.id]
    assert {d.payment_id for d in rows(shop.db)} == {first.id, third.id}


def test_an_error_does_not_resolve_what_was_open(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()
    run(shop.db, provider)

    result = run(shop.db, FlakyProvider(fail_retrieve={payment.payment_intent_id}))

    assert result.errors == 1
    assert len(rows(shop.db)) == 1


def test_a_card_error_other_than_missing_is_an_error_for_that_payment(shop):
    (payment, *_) = _three_payments(shop)
    flaky = FlakyProvider(fail_retrieve={payment.payment_intent_id},
                          error=CardError("Nope", code="api_error"))

    result = run(shop.db, flaky)

    assert (result.checked, result.errors) == (2, 1)


def test_the_run_stops_after_too_many_errors_in_a_row(shop, monkeypatch):
    monkeypatch.setattr(settings, "RECONCILIATION_MAX_CONSECUTIVE_ERRORS", 2)
    payments = _three_payments(shop)
    flaky = FlakyProvider(fail_retrieve={p.payment_intent_id for p in payments})

    result = run(shop.db, flaky)

    assert (result.checked, result.errors, result.aborted) == (0, 2, True)
    assert len(flaky.calls) == 2


def test_a_difference_another_run_recorded_first_does_not_stop_the_run(shop):
    # The daily run and an admin's run for one order can record the same new
    # difference at once; the second hit the unique index and the whole run
    # died there (the task) or answered 500 (the admin route).
    from conftest import TestingSessionLocal
    from sqlalchemy import event

    # The race hits the middle payment of three, after an earlier error, so
    # the run must count on (not reset) its errors and go on to the third.
    first, second, third = _three_payments(shop)
    for payment in (second, third):
        payment.amount = 2600
    shop.db.commit()
    second_id = second.id
    done = []

    def other_run_first(session, flush_context, instances):
        # Between this run's read of the payment's rows and its INSERT.
        if done or not any(isinstance(o, PaymentDiscrepancy) and o.payment_id == second_id
                           for o in session.new):
            return
        done.append(True)
        other = TestingSessionLocal()
        try:
            other.add(PaymentDiscrepancy(
                payment_id=second_id, kind=KIND_AMOUNT, subject="", ours="2600",
                theirs="2500", detected_at=utc_now(), last_seen_at=utc_now()))
            other.commit()
        finally:
            other.close()

    event.listen(shop.db, "before_flush", other_run_first)
    result = run(shop.db, FlakyProvider(fail_retrieve={first.payment_intent_id}))

    assert (result.checked, result.errors, result.aborted) == (1, 2, False)
    assert result.error_payment_ids == [first.id, second.id]
    assert sorted(d.payment_id for d in rows(shop.db)) == [second.id, third.id]
    # Rolled back with the rows: the next run takes the second one first.
    assert third.reconciled_at is not None and second.reconciled_at is None


def test_errors_that_are_not_in_a_row_do_not_stop_the_run(shop, monkeypatch):
    monkeypatch.setattr(settings, "RECONCILIATION_MAX_CONSECUTIVE_ERRORS", 2)
    first, second, third = _three_payments(shop)
    # Never compared, so in id order: first, second, third. Fail third and first.
    flaky = FlakyProvider(fail_retrieve={third.payment_intent_id, first.payment_intent_id})

    result = run(shop.db, flaky)

    assert (result.checked, result.errors, result.aborted) == (1, 2, False)


# -- which payments ----------------------------------------------------------------------

def test_a_checkout_attempt_without_a_payment_intent_yet_is_skipped(shop, provider):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    assert shop.checkout_session(buyer, order["id"]).status_code == 200
    (payment,) = shop.payments(order["id"])
    assert payment.payment_intent_id.startswith("pending-")

    result = run(shop.db, provider)

    assert (result.checked, result.skipped, result.errors) == (1, 0, 0)


@pytest.mark.parametrize("placeholder,status,reported", [
    # The provider may have charged it: tests/integration/test_lost_pay_answer.py.
    ("pending-1c-placeholder", "unknown", True),
    ("pending-1c-p-placeholder", "processing", True),
    # Refused before anything was charged.
    ("pending-1c-p-placeholder", "failed", False),
    # Unconfirmed PaymentIntent, and a session nobody was given: no charge.
    ("pending-placeholder", "unknown", False),
    ("pending-cs-placeholder", "unknown", False),
])
def test_an_attempt_without_a_provider_id_is_reported_only_if_it_may_have_charged(
    shop, provider, placeholder, status, reported
):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    shop.db.add(Payment(
        order_id=order["id"], provider="stripe", payment_intent_id=placeholder,
        amount=int(shop.order(order["id"]).total_amount * 100), currency="USD", status=status,
    ))
    shop.db.commit()

    result = run(shop.db, provider)

    assert (result.checked, result.opened, result.errors) == (int(reported), int(reported), 0)


def test_the_run_is_capped_and_takes_the_least_recently_compared_first(shop, monkeypatch):
    # The window used to be read newest first, so above the cap the older
    # payments were never compared again (audit C-03). Now each run takes
    # the never compared, then those compared longest ago.
    monkeypatch.setattr(settings, "RECONCILIATION_MAX_PAYMENTS", 2)
    first, second, third = _three_payments(shop)
    ids = {first.payment_intent_id: "first", second.payment_intent_id: "second",
           third.payment_intent_id: "third"}
    day_one, day_two, day_three = (_later() + timedelta(days=n) for n in range(3))

    def compared(now):
        provider = FlakyProvider()
        result = run(shop.db, provider, now=now)
        assert (result.checked, result.truncated) == (2, True)
        return [ids[intent] for intent in provider.calls]

    assert compared(day_one) == ["first", "second"]
    assert compared(day_two) == ["third", "first"]
    # Equal stamps go by id.
    assert compared(day_three) == ["second", "first"]
    assert [p.reconciled_at for p in (first, second, third)] == [day_three, day_three, day_two]


def test_a_payment_is_stamped_only_when_it_was_compared(shop):
    first, second, third = _three_payments(shop)
    stamped_before = second.updated_at
    now = _later()

    result = run(shop.db, FlakyProvider(fail_retrieve={first.payment_intent_id}), now=now)

    assert (result.checked, result.errors) == (2, 1)
    # The provider could not answer for the first: it keeps its place in the queue.
    assert [p.reconciled_at for p in (first, second, third)] == [None, now, now]
    # A comparison is not a change to the payment.
    assert second.updated_at == stamped_before


def test_a_run_for_one_order_stamps_its_payments(shop, provider):
    (_, mine), (_, other) = paid(shop), paid(shop)
    now = _later()

    run(shop.db, provider, order_id=mine.order_id, now=now)

    assert (mine.reconciled_at, other.reconciled_at) == (now, None)


def test_a_run_that_fits_the_cap_is_not_truncated(shop, provider, monkeypatch):
    monkeypatch.setattr(settings, "RECONCILIATION_MAX_PAYMENTS", 3)
    _three_payments(shop)

    assert run(shop.db, provider).truncated is False


def _direct_payment(db, order_id, intent_id, *, status="succeeded", amount=2500,
                    created_at=None):
    payment = Payment(
        order_id=order_id, provider="stripe", payment_intent_id=intent_id,
        amount=amount, currency="USD", status=status,
        **({"created_at": created_at} if created_at else {}))
    db.add(payment)
    db.commit()
    return payment


NOW = datetime(2026, 10, 22, 12, 0, 0, tzinfo=UTC)


def _payment_made_at(shop, provider, order_id, created_at):
    intent = provider.create_payment_intent(
        amount=2500, currency="USD", idempotency_key=uuid.uuid4().hex,
        payment_method=PAY_OK)
    provider.confirm_payment_intent(intent.id, return_url="http://localhost:3000/r")
    # Ours says processing, the provider succeeded: a difference when checked.
    return _direct_payment(shop.db, order_id, intent.id, status="processing",
                           created_at=created_at)


@freeze_time(NOW)
def test_the_window_runs_from_the_window_days_back_to_the_minimum_age(shop, provider):
    order = shop.order_of(shop.buyer(), shop.product())
    window = timedelta(days=settings.RECONCILIATION_WINDOW_DAYS)
    age = timedelta(minutes=settings.RECONCILIATION_MIN_AGE_MINUTES)
    inside = {
        "oldest moment": NOW - window,
        "youngest moment": NOW - age,
        "middle": NOW - timedelta(days=2),
    }
    outside = {
        "a second too old": NOW - window - timedelta(seconds=1),
        "a second too young": NOW - age + timedelta(seconds=1),
        "just created": NOW,
    }
    made = {name: _payment_made_at(shop, provider, order["id"], at).id
            for name, at in {**inside, **outside}.items()}

    result = reconcile_payments(shop.db, provider)

    assert result.checked == len(inside)
    assert {d.payment_id for d in rows(shop.db)} == {made[name] for name in inside}


def test_the_window_follows_the_settings(shop, provider, monkeypatch):
    monkeypatch.setattr(settings, "RECONCILIATION_WINDOW_DAYS", 1)
    monkeypatch.setattr(settings, "RECONCILIATION_MIN_AGE_MINUTES", 0)
    order = shop.order_of(shop.buyer(), shop.product())
    with freeze_time(NOW):
        inside = _payment_made_at(shop, provider, order["id"], NOW)
        _payment_made_at(shop, provider, order["id"], NOW - timedelta(days=1, seconds=1))

        result = reconcile_payments(shop.db, provider)

    assert result.checked == 1
    assert {d.payment_id for d in rows(shop.db)} == {inside.id}


def test_one_order_is_checked_whatever_its_age(shop, provider):
    order = shop.order_of(shop.buyer(), shop.product())
    other = shop.order_of(shop.buyer(), shop.product())
    young = _payment_made_at(shop, provider, order["id"], utc_now())
    old = _payment_made_at(shop, provider, order["id"], utc_now() - timedelta(days=90))
    _payment_made_at(shop, provider, other["id"], utc_now() - timedelta(days=2))

    result = reconcile_payments(shop.db, provider, order_id=order["id"])

    assert result.checked == 2
    assert {d.payment_id for d in rows(shop.db)} == {young.id, old.id}


def test_an_order_without_payments_is_a_run_of_nothing(shop, provider):
    order = shop.order_of(shop.buyer(), shop.product())

    result = reconcile_payments(shop.db, provider, order_id=order["id"])

    assert result.as_dict() == {
        "checked": 0, "skipped": 0, "errors": 0, "opened": 0, "resolved": 0,
        "truncated": False, "aborted": False}


# -- the task and its schedule -----------------------------------------------------------

def test_the_task_reconciles_with_the_configured_provider(shop, tasks_db):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()

    with freeze_time(_later()):
        outcome = tasks.check_payment_reconciliation()

    assert outcome["checked"] == 1 and outcome["opened"] == 1
    assert found(shop.db) == [(KIND_AMOUNT, "", "2600", "2500")]


def test_the_task_can_be_limited_to_one_order(shop, tasks_db):
    order, payment = paid(shop)
    _, other = paid(shop)
    payment.amount = other.amount = 2600
    shop.db.commit()

    outcome = tasks.check_payment_reconciliation(order_id=order["id"])

    assert outcome["checked"] == 1
    assert {d.payment_id for d in rows(shop.db)} == {payment.id}


def test_beat_runs_it_daily_at_a_quiet_hour():
    entry = tasks.celery.conf.beat_schedule["check-payment-reconciliation"]

    assert entry["task"] == "check_payment_reconciliation"
    assert entry["schedule"] == crontab(hour=3, minute=15)
    assert tasks.celery.amqp.router.route({}, "check_payment_reconciliation", args=(), kwargs={})["queue"].name == "stats"


def test_the_existing_beat_entries_are_unchanged():
    assert list(tasks.celery.conf.beat_schedule)[:3] == [
        "cleanup-inactive-accounts", "check-low-stock", "cancel-expired-unpaid-orders",
    ]


def test_newly_opened_discrepancy_records_last_seen_at(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    shop.db.commit()
    now = utc_now() + timedelta(hours=2)

    result = run(shop.db, provider, now=now)
    assert result.opened == 1
    (row,) = rows(shop.db)
    assert row.last_seen_at == now
    assert row.detected_at == now


def test_multiple_differences_reopening_increment_opened_count(shop, provider):
    _, payment = paid(shop)
    payment.amount = 2600
    payment.status = "processing"
    shop.db.commit()
    run(shop.db, provider)
    assert len(rows(shop.db)) == 2

    payment.amount = 2500
    payment.status = "succeeded"
    shop.db.commit()
    resolved_res = run(shop.db, provider)
    assert resolved_res.resolved == 2

    payment.amount = 2600
    payment.status = "processing"
    shop.db.commit()
    reopen_res = run(shop.db, provider)
    assert reopen_res.opened == 2


def test_reconcile_payments_query_limits_to_cap_plus_one(shop, provider, monkeypatch):
    monkeypatch.setattr(settings, "RECONCILIATION_MAX_PAYMENTS", 2)
    captured = []
    orig_scalars = shop.db.scalars

    def spy_scalars(statement, *args, **kwargs):
        captured.append(statement)
        return orig_scalars(statement, *args, **kwargs)

    monkeypatch.setattr(shop.db, "scalars", spy_scalars)
    run(shop.db, provider)

    assert len(captured) >= 1
    assert captured[0]._limit == 3


def test_pending_checkout_sessions_skipped_and_loop_continues(shop, provider):
    paid(shop)
    buyer = shop.buyer()
    order1 = shop.order_of(buyer, shop.product())
    order2 = shop.order_of(buyer, shop.product())
    assert shop.checkout_session(buyer, order1["id"]).status_code == 200
    assert shop.checkout_session(buyer, order2["id"]).status_code == 200

    result = run(shop.db, provider)
    assert result.skipped == 0
    assert result.checked == 3


def test_multiple_payments_opening_discrepancies_accumulate(shop, provider):
    _, p1 = paid(shop)
    _, p2 = paid(shop)
    p1.amount = 2600
    p2.amount = 2600
    shop.db.commit()

    result = run(shop.db, provider)
    assert result.checked >= 2
    assert result.opened == 2


def test_multiple_payments_resolving_discrepancies_accumulate(shop, provider):
    _, p1 = paid(shop)
    _, p2 = paid(shop)
    p1.amount = 2600
    p2.amount = 2600
    shop.db.commit()
    run(shop.db, provider)

    p1.amount = 2500
    p2.amount = 2500
    shop.db.commit()

    result = run(shop.db, provider)
    assert result.checked >= 2
    assert result.resolved == 2


def test_reconciliation_cap_warning_log_carries_limit(shop, provider, monkeypatch, caplog):
    """Kills:
    app.services.reconciliation.x_reconcile_payments__mutmut_37
    app.services.reconciliation.x_reconcile_payments__mutmut_38
    app.services.reconciliation.x_reconcile_payments__mutmut_39
    """
    monkeypatch.setattr(settings, "RECONCILIATION_MAX_PAYMENTS", 2)
    paid(shop)
    paid(shop)
    paid(shop)
    with caplog.at_level("WARNING", logger="app.services.reconciliation"):
        run(shop.db, provider)
    record = next(
        r for r in caplog.records
        if r.levelname == "WARNING" and "Reconciliation: more than" in r.getMessage()
    )
    assert record.args == (2,)
    assert record.getMessage() == (
        "Reconciliation: more than 2 payments in the window; "
        "the most recently compared wait for the next run"
    )


def test_reconciliation_soft_time_limit_logs_warning_and_aborts(shop, caplog):
    """Kills:
    app.services.reconciliation.x_reconcile_payments__mutmut_79
    """
    from celery.exceptions import SoftTimeLimitExceeded

    class _TimeLimitProvider:
        def retrieve_payment_intent(self, pi_id):
            raise SoftTimeLimitExceeded()

    paid(shop)
    with caplog.at_level("WARNING", logger="app.services.reconciliation"):
        result = run(shop.db, _TimeLimitProvider())
    assert result.aborted is True
    record = next(
        r for r in caplog.records
        if r.levelname == "WARNING" and r.getMessage() == "Reconciliation task exceeded soft time limit; stopping cleanly"
    )
    assert record.getMessage() == "Reconciliation task exceeded soft time limit; stopping cleanly"


def test_reconciliation_provider_error_logs_payment_and_error_details(shop, caplog):
    """Kills:
    app.services.reconciliation.x_reconcile_payments__mutmut_87
    app.services.reconciliation.x_reconcile_payments__mutmut_88
    app.services.reconciliation.x_reconcile_payments__mutmut_89
    """
    class _FailingProvider:
        def retrieve_payment_intent(self, pi_id):
            raise PaymentProviderTimeoutError("network unreachable")

    _, payment = paid(shop)
    with caplog.at_level("WARNING", logger="app.services.reconciliation"):
        run(shop.db, _FailingProvider())
    record = next(
        r for r in caplog.records
        if r.levelname == "WARNING" and "could not be compared" in r.getMessage()
    )
    expected = f"Reconciliation: payment {payment.id} ({payment.payment_intent_id}) could not be compared: network unreachable"
    assert record.getMessage() == expected


def test_reconciliation_finished_logs_summary_dict(shop, provider, caplog):
    """Kills:
    app.services.reconciliation.x_reconcile_payments__mutmut_127
    app.services.reconciliation.x_reconcile_payments__mutmut_128
    app.services.reconciliation.x_reconcile_payments__mutmut_129
    app.services.reconciliation.x_reconcile_payments__mutmut_130
    """
    paid(shop)
    with caplog.at_level("INFO", logger="app.services.reconciliation"):
        result = run(shop.db, provider)
    record = next(
        r for r in caplog.records
        if r.levelname == "INFO" and "Reconciliation finished:" in str(r.msg)
    )
    # logging keeps a lone mapping argument as the mapping itself.
    assert record.args == result.as_dict()
    assert record.getMessage() == f"Reconciliation finished: {result.as_dict()}"


def test_an_open_dispute_past_its_evidence_due_date_is_reported_and_resolved_when_closed(
    shop, provider
):
    _, payment = paid(shop)
    # Age the payment outside RECONCILIATION_WINDOW_DAYS: an overdue dispute
    # still brings the payment into the run and resolves once closed.
    payment.created_at = utc_now() - timedelta(days=settings.RECONCILIATION_WINDOW_DAYS + 10)
    due_by = utc_now() - timedelta(hours=2)
    dispute = PaymentDispute(
        payment_id=payment.id,
        dispute_id="du_overdue_1",
        amount=payment.amount,
        currency=payment.currency,
        status="needs_response",
        reason="fraudulent",
        evidence_due_by=due_by,
    )
    shop.db.add(dispute)
    shop.db.commit()

    first = run(shop.db, provider, now=utc_now())
    assert (first.checked, first.opened) == (1, 1)
    assert found(shop.db) == [
        (
            KIND_DISPUTE_PAST_DUE,
            "du_overdue_1",
            f"needs_response due {due_by.isoformat().replace('+00:00', 'Z')}",
            None,
        )
    ]

    # Idempotent while still open.
    second = run(shop.db, provider, now=utc_now() + timedelta(hours=1))
    assert (second.opened, second.resolved) == (0, 0)

    # Closing the dispute resolves the discrepancy on the next run.
    dispute.status = "won"
    dispute.closed_at = utc_now()
    shop.db.commit()

    third = run(shop.db, provider, now=utc_now() + timedelta(hours=2))
    assert (third.checked, third.resolved) == (1, 1)
    assert found(shop.db) == []


# -- dispute window extensions and multi-dispute snapshots -------------------------------

def _outside_window(now: datetime) -> datetime:
    """A payment creation timestamp older than RECONCILIATION_WINDOW_DAYS."""
    return now - timedelta(days=settings.RECONCILIATION_WINDOW_DAYS + 10)


def _inside_window(now: datetime) -> datetime:
    """A payment creation timestamp comfortably inside the reconciliation window."""
    return now - timedelta(minutes=settings.RECONCILIATION_MIN_AGE_MINUTES + 10)


def test_an_open_dispute_due_at_exactly_now_does_not_extend_the_window(shop, provider):
    now = utc_now()
    _, payment = paid(shop)
    payment.created_at = _outside_window(now)
    shop.db.add(PaymentDispute(
        payment_id=payment.id, dispute_id="du_due_exact_out", amount=payment.amount,
        currency=payment.currency, status="needs_response", reason="fraudulent",
        evidence_due_by=now,
    ))
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert result.checked == 0
    shop.db.expire_all()
    assert shop.db.get(Payment, payment.id).reconciled_at is None


def test_an_open_dispute_due_at_exactly_now_is_not_past_due(shop, provider):
    now = utc_now()
    _, payment = paid(shop)
    payment.created_at = _inside_window(now)
    shop.db.add(PaymentDispute(
        payment_id=payment.id, dispute_id="du_due_exact_in", amount=payment.amount,
        currency=payment.currency, status="needs_response", reason="fraudulent",
        evidence_due_by=now,
    ))
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert (result.checked, result.opened) == (1, 0)
    assert found(shop.db) == []


def test_an_overdue_dispute_only_extends_the_window_for_its_own_payment(shop, provider):
    now = utc_now()
    _, disputed = paid(shop)
    _, clean = paid(shop)
    disputed.created_at = _outside_window(now)
    clean.created_at = _outside_window(now)
    shop.db.add(PaymentDispute(
        payment_id=disputed.id, dispute_id="du_own_only", amount=disputed.amount,
        currency=disputed.currency, status="needs_response", reason="fraudulent",
        evidence_due_by=now - timedelta(hours=1),
    ))
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert result.checked == 1
    shop.db.expire_all()
    assert shop.db.get(Payment, disputed.id).reconciled_at == now
    assert shop.db.get(Payment, clean.id).reconciled_at is None


def test_disputes_that_are_closed_or_not_yet_due_do_not_extend_the_window(shop, provider):
    now = utc_now()
    _, closed_past = paid(shop)
    _, open_future = paid(shop)
    closed_past.created_at = _outside_window(now)
    open_future.created_at = _outside_window(now)
    shop.db.add_all([
        PaymentDispute(
            payment_id=closed_past.id, dispute_id="du_closed_past", amount=closed_past.amount,
            currency=closed_past.currency, status="won", reason="fraudulent",
            evidence_due_by=now - timedelta(hours=2), closed_at=now - timedelta(hours=3),
        ),
        PaymentDispute(
            payment_id=open_future.id, dispute_id="du_open_future", amount=open_future.amount,
            currency=open_future.currency, status="needs_response", reason="fraudulent",
            evidence_due_by=now + timedelta(hours=2),
        ),
    ])
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert result.checked == 0


def test_an_unresolved_past_due_discrepancy_only_extends_the_window_for_its_own_payment(
    shop, provider
):
    now = utc_now()
    _, target = paid(shop)
    _, unrelated = paid(shop)
    target.created_at = _outside_window(now)
    unrelated.created_at = _outside_window(now)
    shop.db.add(PaymentDispute(
        payment_id=target.id, dispute_id="du_resolved_target", amount=target.amount,
        currency=target.currency, status="won", reason="fraudulent",
        evidence_due_by=now - timedelta(hours=3), closed_at=now - timedelta(hours=1),
    ))
    shop.db.add(PaymentDiscrepancy(
        payment_id=target.id, kind=KIND_DISPUTE_PAST_DUE, subject="du_resolved_target",
        ours="needs_response", theirs=None,
        detected_at=now - timedelta(hours=2), last_seen_at=now - timedelta(hours=2),
    ))
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert (result.checked, result.resolved) == (1, 1)
    shop.db.expire_all()
    assert shop.db.get(Payment, target.id).reconciled_at == now
    assert shop.db.get(Payment, unrelated.id).reconciled_at is None


def test_other_or_resolved_discrepancies_do_not_extend_the_window(shop, provider):
    now = utc_now()
    _, other_kind = paid(shop)
    _, already_resolved = paid(shop)
    other_kind.created_at = _outside_window(now)
    already_resolved.created_at = _outside_window(now)
    shop.db.add_all([
        PaymentDiscrepancy(
            payment_id=other_kind.id, kind=KIND_AMOUNT, subject="",
            ours="2600", theirs="2500",
            detected_at=now - timedelta(hours=2), last_seen_at=now - timedelta(hours=2),
        ),
        PaymentDiscrepancy(
            payment_id=already_resolved.id, kind=KIND_DISPUTE_PAST_DUE, subject="du_done",
            ours="needs_response", theirs=None,
            detected_at=now - timedelta(hours=3), last_seen_at=now - timedelta(hours=2),
            resolved_at=now - timedelta(hours=1),
        ),
    ])
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert result.checked == 0


def test_reconciling_a_payment_with_multiple_disputes_reports_each_past_due_dispute(
    shop, provider
):
    now = utc_now()
    _, payment = paid(shop)
    payment.created_at = _inside_window(now)
    due_one = now - timedelta(hours=3)
    due_two = now - timedelta(hours=1)
    shop.db.add_all([
        PaymentDispute(
            payment_id=payment.id, dispute_id="du_multi_1", amount=1000,
            currency=payment.currency, status="needs_response", reason="fraudulent",
            evidence_due_by=due_one,
        ),
        PaymentDispute(
            payment_id=payment.id, dispute_id="du_multi_2", amount=1500,
            currency=payment.currency, status="under_review", reason="duplicate",
            evidence_due_by=due_two,
        ),
    ])
    shop.db.commit()

    result = run(shop.db, provider, now=now)

    assert (result.checked, result.opened) == (1, 2)
    assert found(shop.db) == [
        (
            KIND_DISPUTE_PAST_DUE,
            "du_multi_1",
            f"needs_response due {due_one.isoformat().replace('+00:00', 'Z')}",
            None,
        ),
        (
            KIND_DISPUTE_PAST_DUE,
            "du_multi_2",
            f"under_review due {due_two.isoformat().replace('+00:00', 'Z')}",
            None,
        ),
    ]
