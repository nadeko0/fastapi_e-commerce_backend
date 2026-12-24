"""
Daily reconciliation: compare our payment records with the provider's and
record every difference (PaymentDiscrepancy).

Tests prove the code is right; this catches what goes wrong anyway - a
webhook that never arrived, a refund made in the Stripe Dashboard while we
were down, a bug nobody tested. Per payment it compares

- the status (ours: succeeded / failed / canceled / still in flight, against
  the PaymentIntent's),
- the amount (received, for a succeeded one) and the currency,
- the total refunded: our Payment.amount_refunded against the sum of the
  provider's refunds that did or may still return money (not failed or
  canceled), as the rest of the code counts it,
- every refund: one the provider has and we do not, one we have and the
  provider does not, and a refund's status and amount.

It only reports. A payment is NOT flagged requires_manual_review: that flag
means "this charge did not pay the order" and makes /refund pass over the
payment and the order's refunded state stop following its refunds, so
setting it on the charge that did pay the order would make it unrefundable.
The discrepancy rows (GET /admin/reconciliation/discrepancies) are the flag.

A run compares at most RECONCILIATION_MAX_PAYMENTS payments, those compared
longest ago first (Payment.reconciled_at, NULL first): above the cap the rest
of the window comes round on the next runs instead of never.

Idempotent: a difference is one row per (payment, kind, subject); seeing it
again updates the row, a difference that is gone is marked resolved, and one
that comes back reopens its row.

The provider is called with no database transaction open and one payment at a
time: what a payment looked like is read first, the provider asked, and the
rows written and committed afterwards. A webhook landing in between shows as
a difference until the next run finds it gone.
"""
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import Row, and_, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import as_utc, utc_now
from app.core.config import settings
from app.models.enums import OrderStatus
from app.models.payment import Payment
from app.models.payment_discrepancy import (
    KIND_AMOUNT,
    KIND_CANCELLED_NOT_REFUNDED,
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
from app.models.payment_ledger import DISPUTE_CLOSED_STATUSES, PaymentDispute
from app.services.payment.attempts import _PENDING_ONE_CALL_ID_PREFIX
from app.services.payment.base import PaymentProvider
from app.services.payment.exceptions import CardError, PaymentProviderError
from app.services.payment.types import (
    CheckoutSessionStatus,
    PaymentIntent,
    PaymentIntentStatus,
    Refund,
)

logger = logging.getLogger(__name__)

# Payment.payment_intent_id of a Checkout Session attempt before the customer
# completed the hosted page (app/api/v1/orders/, _PENDING_INTENT_ID_PREFIX):
# there is no PaymentIntent to ask about yet.
PENDING_INTENT_ID_PREFIX = "pending-"

# Refund statuses whose money is not going back to the customer; they are
# left out of the provider's refunded total, like Payment.amount_refunded.
_REFUND_NOT_RETURNED = ("failed", "canceled")

_S = PaymentIntentStatus
# Payment.status -> the PaymentIntent statuses it agrees with.
_EXPECTED_INTENT_STATUS: dict[str, set[PaymentIntentStatus]] = {
    "succeeded": {_S.SUCCEEDED},
    "canceled": {_S.CANCELED},
    # A declined attempt waits for another card; a timed-out one never
    # reached the provider. Succeeded or still processing there is a
    # difference: the money may have been taken.
    "failed": {
        _S.REQUIRES_PAYMENT_METHOD, _S.REQUIRES_CONFIRMATION, _S.REQUIRES_ACTION, _S.CANCELED,
    },
    "processing": {_S.PROCESSING, _S.REQUIRES_CONFIRMATION},
    # A /pay request that timed out: the provider may have got no further
    # than creating the intent, or may have confirmed it.
    "unknown": {_S.PROCESSING, _S.REQUIRES_CONFIRMATION},
    "requires_action": {_S.REQUIRES_ACTION},
}


@dataclass(frozen=True)
class Difference:
    kind: str
    subject: str
    ours: str | None
    theirs: str | None


@dataclass(frozen=True)
class RefundSnapshot:
    refund_id: str
    amount: int
    status: str


@dataclass(frozen=True)
class DisputeSnapshot:
    dispute_id: str
    status: str
    evidence_due_by: datetime | None


@dataclass(frozen=True)
class PaymentSnapshot:
    """What one payment looked like when the run read it."""

    id: int
    payment_intent_id: str
    status: str
    amount: int
    amount_refunded: int
    currency: str
    refunds: tuple[RefundSnapshot, ...]
    disputes: tuple[DisputeSnapshot, ...] = ()
    owed: int = 0             # what a cancelled order's customer has not got back


@dataclass
class ReconciliationResult:
    checked: int = 0          # payments compared with the provider
    skipped: int = 0          # stays 0: the query leaves out what has nothing to ask about
    errors: int = 0           # payments the provider could not answer for
    opened: int = 0           # differences newly found or found again
    resolved: int = 0         # differences that are gone
    # More payments in the window than RECONCILIATION_MAX_PAYMENTS: the run
    # took the least recently compared, the rest wait for a later run.
    truncated: bool = False
    aborted: bool = False     # stopped early: too many provider failures in a row
    error_payment_ids: list[int] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked, "skipped": self.skipped, "errors": self.errors,
            "opened": self.opened, "resolved": self.resolved,
            "truncated": self.truncated, "aborted": self.aborted,
        }


def snapshot_payment(payment: Payment) -> PaymentSnapshot:
    return PaymentSnapshot(
        id=payment.id,
        payment_intent_id=payment.payment_intent_id,
        status=payment.status,
        amount=payment.amount,
        amount_refunded=payment.amount_refunded,
        currency=payment.currency,
        refunds=tuple(
            RefundSnapshot(r.refund_id, r.amount, r.status)
            for r in sorted(payment.refunds, key=lambda r: r.id)
        ),
        disputes=tuple(
            DisputeSnapshot(d.dispute_id, d.status, d.evidence_due_by)
            for d in sorted(getattr(payment, "disputes", ()), key=lambda d: d.id)
        ),
        owed=_owed_to_customer(payment),
    )


def _owed_to_customer(payment: Payment) -> int:
    """What is left of the charge that paid an order since cancelled: nothing
    else reminds of it (a flagged charge has its own list)."""
    if (payment.order.status != OrderStatus.CANCELLED or payment.status != "succeeded"
            or payment.requires_manual_review):
        return 0
    lost = sum(d.amount for d in payment.disputes
               if d.status == "lost" and d.currency == payment.currency)
    return max(payment.amount - payment.amount_refunded - lost, 0)


def provider_refunded_total(refunds: list[Refund]) -> int:
    return sum(r.amount for r in refunds if _refund_status(r) not in _REFUND_NOT_RETURNED)


def _refund_status(refund: Refund) -> str:
    return refund.provider_status or refund.status.value


def _past_due_dispute_differences(
    disputes: tuple[DisputeSnapshot, ...], now: datetime
) -> list[Difference]:
    """Report any local dispute still open past its evidence due date."""
    checked_at = as_utc(now)
    found: list[Difference] = []
    for dispute in sorted(disputes, key=lambda d: d.dispute_id):
        if (
            dispute.status not in DISPUTE_CLOSED_STATUSES
            and dispute.evidence_due_by is not None
            and as_utc(dispute.evidence_due_by) < checked_at
        ):
            due = as_utc(dispute.evidence_due_by).isoformat().replace("+00:00", "Z")
            found.append(Difference(
                KIND_DISPUTE_PAST_DUE,
                dispute.dispute_id,
                f"{dispute.status} due {due}",
                None,
            ))
    return found


def compare(
    payment: PaymentSnapshot,
    intent: PaymentIntent | None,
    refunds: list[Refund],
    *,
    now: datetime | None = None,
) -> list[Difference]:
    """Every way `payment` differs from the provider's `intent` and
    `refunds`, plus any local open dispute past its evidence due date.
    `intent` None means the provider has no such payment."""
    if intent is None:
        return [Difference(KIND_PAYMENT_MISSING, "", payment.payment_intent_id, None)]

    found: list[Difference] = []
    if intent.status not in _EXPECTED_INTENT_STATUS.get(payment.status, set()):
        found.append(Difference(KIND_STATUS, "", payment.status, intent.status.value))

    charged = intent.amount_received if intent.status == _S.SUCCEEDED else intent.amount
    if payment.amount != charged:
        found.append(Difference(KIND_AMOUNT, "", str(payment.amount), str(charged)))
    if payment.currency.upper() != intent.currency.upper():
        found.append(Difference(KIND_CURRENCY, "", payment.currency, intent.currency))

    their_total = provider_refunded_total(refunds)
    if payment.amount_refunded != their_total:
        found.append(
            Difference(KIND_REFUNDED_TOTAL, "", str(payment.amount_refunded), str(their_total))
        )

    ours = {r.refund_id: r for r in payment.refunds}
    theirs = {r.id: r for r in refunds}
    for refund_id in sorted(ours.keys() | theirs.keys()):
        ours_r, theirs_r = ours.get(refund_id), theirs.get(refund_id)
        if theirs_r is None:
            assert ours_r is not None, "refund_id in union must be in ours when absent from theirs"
            found.append(Difference(
                KIND_REFUND_UNKNOWN, refund_id, f"{ours_r.status} {ours_r.amount}", None))
        elif ours_r is None:
            found.append(Difference(
                KIND_REFUND_NOT_RECORDED, refund_id, None,
                f"{_refund_status(theirs_r)} {theirs_r.amount}"))
        else:
            if ours_r.status != _refund_status(theirs_r):
                found.append(Difference(
                    KIND_REFUND_STATUS, refund_id, ours_r.status, _refund_status(theirs_r)))
            if ours_r.amount != theirs_r.amount:
                found.append(Difference(
                    KIND_REFUND_AMOUNT, refund_id, str(ours_r.amount), str(theirs_r.amount)))
    if payment.owed:
        found.append(Difference(KIND_CANCELLED_NOT_REFUNDED, "", str(payment.owed), None))
    found.extend(_past_due_dispute_differences(payment.disputes, now or utc_now()))
    return found


def record(
    db: Session, payment_id: int, found: list[Difference], now: datetime
) -> tuple[int, int]:
    """Bring the payment's discrepancy rows in line with `found`, stamp the
    payment's reconciled_at, and commit. Returns (opened, resolved): rows
    created or reopened, rows closed."""
    rows = {
        (d.kind, d.subject): d
        for d in db.scalars(
            select(PaymentDiscrepancy).where(PaymentDiscrepancy.payment_id == payment_id)
        )
    }
    opened = resolved = 0
    seen = set()
    for diff in found:
        key = (diff.kind, diff.subject)
        seen.add(key)
        row = rows.get(key)
        if row is None:
            db.add(PaymentDiscrepancy(
                payment_id=payment_id, kind=diff.kind, subject=diff.subject,
                ours=diff.ours, theirs=diff.theirs, detected_at=now, last_seen_at=now,
            ))
            opened += 1
            continue
        if row.resolved_at is not None:
            row.resolved_at = None
            row.detected_at = now
            opened += 1
        row.ours, row.theirs, row.last_seen_at = diff.ours, diff.theirs, now
    for key, row in rows.items():
        if key not in seen and row.resolved_at is None:
            row.resolved_at = now
            resolved += 1
    # Written after the rows and committed with them, so a payment whose rows
    # were not written (IntegrityError) keeps its place in the queue.
    # updated_at is kept: a comparison is not a change to the payment.
    db.flush()
    db.execute(
        update(Payment)
        .where(Payment.id == payment_id)
        .values(reconciled_at=now, updated_at=Payment.updated_at)
    )
    db.commit()
    return opened, resolved


def _ask_provider(
    provider: PaymentProvider, payment_intent_id: str
) -> tuple[PaymentIntent | None, list[Refund]]:
    """The provider's PaymentIntent and refunds; (None, []) if it has no
    such PaymentIntent. Raises PaymentProviderError for any other failure."""
    try:
        intent = provider.retrieve_payment_intent(payment_intent_id)
    except CardError as e:
        if e.code != "resource_missing":
            raise
        return None, []
    return intent, provider.list_refunds(payment_intent_id)


def _compare_session(
    provider: PaymentProvider, session_id: str, ours_status: str
) -> list[Difference]:
    """A KIND_STATUS difference when Stripe says the Checkout Session was paid
    but our attempt never learnt it (its completion webhook was lost)."""
    try:
        session = provider.retrieve_checkout_session(session_id)
    except CardError as e:
        if e.code != "resource_missing":
            raise
        return [Difference(KIND_PAYMENT_MISSING, "", session_id, None)]
    if session.status == CheckoutSessionStatus.COMPLETE or session.payment_status == "paid":
        return [Difference(
            KIND_STATUS, "", ours_status, f"session {session.status.value}/{session.payment_status}"
        )]
    return []


def reconcile_payments(
    db: Session,
    provider: PaymentProvider,
    *,
    order_id: int | None = None,
    now: datetime | None = None,
) -> ReconciliationResult:
    """Reconcile the payments of the window (see the RECONCILIATION_*
    settings), or every payment of `order_id` whatever its age, at most
    RECONCILIATION_MAX_PAYMENTS of them, least recently compared first. A
    payment compared and recorded gets reconciled_at = `now`; one the
    provider could not answer for keeps its place for the next run. Stripe
    errors for one payment are counted and the run goes on with the next."""
    now = now or utc_now()
    query = select(Payment.id)
    if order_id is not None:
        query = query.where(Payment.order_id == order_id)
    else:
        in_window = and_(
            Payment.created_at >= now - timedelta(days=settings.RECONCILIATION_WINDOW_DAYS),
            Payment.created_at <= now - timedelta(minutes=settings.RECONCILIATION_MIN_AGE_MINUTES),
        )
        has_overdue_dispute = exists(
            select(PaymentDispute.id).where(
                PaymentDispute.payment_id == Payment.id,
                PaymentDispute.status.notin_(DISPUTE_CLOSED_STATUSES),
                PaymentDispute.evidence_due_by.isnot(None),
                PaymentDispute.evidence_due_by < now,
            )
        )
        # Settled on our side, not by the provider: compared until resolved,
        # also after the payment has left the window.
        has_unresolved_local_discrepancy = exists(
            select(PaymentDiscrepancy.id).where(
                PaymentDiscrepancy.payment_id == Payment.id,
                PaymentDiscrepancy.kind.in_((KIND_DISPUTE_PAST_DUE, KIND_CANCELLED_NOT_REFUNDED)),
                PaymentDiscrepancy.resolved_at.is_(None),
            )
        )
        query = query.where(or_(in_window, has_overdue_dispute, has_unresolved_local_discrepancy))
    # A placeholder with no session has nothing to ask the provider about. It
    # is left out, except a /pay attempt still open: Stripe may have charged
    # it, so it is reported for a person to look up in the Dashboard.
    query = query.where(or_(
        ~Payment.payment_intent_id.startswith(PENDING_INTENT_ID_PREFIX),
        Payment.checkout_session_id.isnot(None),
        and_(
            Payment.payment_intent_id.startswith(_PENDING_ONE_CALL_ID_PREFIX),
            Payment.status.in_(("processing", "unknown")),
        ),
    ))
    # Least recently compared first (never compared before all), so above the
    # cap every payment of the window still comes round on a later run.
    # One more than the cap, to know whether the cap cut anything off.
    limit = settings.RECONCILIATION_MAX_PAYMENTS
    ids = list(db.scalars(
        query.order_by(Payment.reconciled_at.asc().nulls_first(), Payment.id).limit(limit + 1)
    ))

    result = ReconciliationResult(truncated=len(ids) > limit)
    if result.truncated:
        logger.warning(
            "Reconciliation: more than %s payments in the window; "
            "the most recently compared wait for the next run",
            limit,
        )
    consecutive_errors = 0
    for payment_id in ids[:limit]:
        payment = db.get(Payment, payment_id)
        assert payment is not None, "payment_id was selected from Payment table"
        ours_status = payment.status
        no_provider_id = payment.payment_intent_id.startswith(PENDING_INTENT_ID_PREFIX)
        # A Checkout attempt whose checkout.session.completed never arrived
        # still looks pending: the session is the only place that shows it.
        session_id = payment.checkout_session_id if no_provider_id else None
        snapshot = snapshot_payment(payment)
        # End the read transaction: no connection waits on the provider.
        db.commit()
        try:
            if session_id is not None:
                found = _compare_session(provider, session_id, ours_status)
            elif no_provider_id:
                found = [Difference(KIND_STATUS, "", ours_status, None)]
            else:
                intent, refunds = _ask_provider(provider, snapshot.payment_intent_id)
                found = compare(snapshot, intent, refunds, now=now)
        except SoftTimeLimitExceeded:
            logger.warning("Reconciliation task exceeded soft time limit; stopping cleanly")
            result.aborted = True
            break
        except PaymentProviderError as e:
            logger.warning(
                "Reconciliation: payment %s (%s) could not be compared: %s",
                payment_id, snapshot.payment_intent_id, e,
            )
            result.errors += 1
            result.error_payment_ids.append(payment_id)
            consecutive_errors += 1
            if consecutive_errors >= settings.RECONCILIATION_MAX_CONSECUTIVE_ERRORS:
                result.aborted = True
                break
            continue
        consecutive_errors = 0
        try:
            opened, resolved = record(db, payment_id, found, now)
        except IntegrityError:
            # Another run (the daily one and an admin's for one order) recorded
            # the same new difference first (uix_payment_discrepancy). Theirs
            # stands; this payment counts as an error and the run goes on.
            db.rollback()
            logger.warning("Reconciliation: payment %s was recorded by another run", payment_id)
            result.errors += 1
            result.error_payment_ids.append(payment_id)
            continue
        result.checked += 1
        result.opened += opened
        result.resolved += resolved
    db.commit()  # nothing is left open when the last payment was skipped
    logger.info("Reconciliation finished: %s", result.as_dict())
    return result


def open_discrepancies(
    db: Session, *, page: int, size: int, order_id: int | None = None,
    order_by: Sequence[Any] | None = None,
) -> tuple[Sequence[Row[PaymentDiscrepancy, Payment]], int]:
    """A page of the unresolved discrepancies, oldest first, each with its
    payment, and how many there are in all."""
    query = (
        select(PaymentDiscrepancy, Payment)
        .join(Payment, Payment.id == PaymentDiscrepancy.payment_id)
        .where(PaymentDiscrepancy.resolved_at.is_(None))
    )
    if order_id is not None:
        query = query.where(Payment.order_id == order_id)
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    assert total is not None, "count() query always returns an integer"
    rows = db.execute(
        query.order_by(*(order_by or (PaymentDiscrepancy.detected_at, PaymentDiscrepancy.id)))
        .offset((page - 1) * size)
        .limit(size)
    ).all()
    return rows, total
