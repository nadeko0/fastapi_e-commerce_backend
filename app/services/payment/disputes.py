"""Stripe charge.dispute.* webhook handling."""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.clock import utc_now
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_ledger import DISPUTE_CLOSED_STATUSES, PaymentDispute
from app.services.payment.refund_ledger import _settle_refunds
from app.services.stripe_event_redaction import _object_id

# The name the code logged under before it moved: log filters and tests keep matching.
logger = logging.getLogger("app.services.stripe_events")

# charge.dispute.*: a chargeback or inquiry (Dispute object: id, amount,
# currency, payment_intent, status, reason).
_DISPUTE_EVENT_TYPES = (
    "charge.dispute.created",
    "charge.dispute.updated",
    "charge.dispute.closed",
    "charge.dispute.funds_withdrawn",
    "charge.dispute.funds_reinstated",
)

# Stripe's open dispute statuses in the order a dispute passes through them: inquiry
# (warning_*), chargeback, appeal (docs.stripe.com/disputes/how-disputes-work).
_OPEN_DISPUTE_RANK = {status: rank for rank, status in enumerate((
    "warning_needs_response", "warning_under_review", "needs_response", "under_review",
    "appeal_needs_response", "appeal_under_review"))}


class DisputePaymentNotFound(Exception):
    """A charge.dispute.* event names a PaymentIntent that has no local
    Payment row yet. Retried with backoff so a dispute is never lost."""

    def __init__(self, dispute_id: str, payment_intent_id: str) -> None:
        self.dispute_id = dispute_id
        self.payment_intent_id = payment_intent_id
        super().__init__(
            f"No local payment found for dispute {dispute_id} "
            f"(payment_intent {payment_intent_id})"
        )


def _should_ignore_dispute_update(dispute: PaymentDispute | None, status: str) -> bool:
    """Whether an incoming status update for an existing dispute should be
    ignored as stale or out-of-order.

    Once closed a dispute is final, with one exception: Stripe documents that
    in rare "late win" cases a lost dispute can be reversed to won and the
    funds returned (https://docs.stripe.com/disputes/how-disputes-work).
    """
    if dispute is None:
        return False
    if dispute.status == "lost" and status == "won":
        return False
    if dispute.status in DISPUTE_CLOSED_STATUSES:
        return True
    # A status Stripe added later has no rank and is applied as received.
    return (
        status in _OPEN_DISPUTE_RANK
        and _OPEN_DISPUTE_RANK.get(dispute.status, -1) > _OPEN_DISPUTE_RANK[status]
    )


def _evidence_details(object_data: dict[str, Any]) -> dict[str, Any]:
    """The PaymentDispute columns from a Dispute's evidence_details; empty
    when the event carries none (the stored values stay). A field of the
    wrong type is stored as None (not reported)."""
    details = object_data.get("evidence_details")
    if not isinstance(details, dict):
        return {}

    def _flag(name: str) -> bool | None:
        value = details.get(name)
        return value if isinstance(value, bool) else None

    due_by = details.get("due_by")
    count = details.get("submission_count")
    method = details.get("submission_method")
    return {
        "evidence_due_by": (
            datetime.fromtimestamp(due_by, UTC)
            if isinstance(due_by, int) and not isinstance(due_by, bool)
            else None
        ),
        "evidence_has_evidence": _flag("has_evidence"),
        "evidence_past_due": _flag("past_due"),
        "evidence_submission_count": (
            count if isinstance(count, int) and not isinstance(count, bool) else None
        ),
        "evidence_submission_method": method if isinstance(method, str) else None,
    }


def _parse_dispute_amount(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return None


def _parse_dispute_currency(raw: Any) -> str | None:
    if isinstance(raw, str) and len(raw) == 3:
        return raw.upper()
    return None


def _upsert_dispute(
    db: Session,
    payment_row: Payment,
    dispute: PaymentDispute | None,
    dispute_id: str,
    object_data: dict[str, Any],
) -> PaymentDispute:
    parsed_amount = _parse_dispute_amount(object_data.get("amount"))
    reported_currency = _parse_dispute_currency(object_data.get("currency"))
    if dispute is None:
        reason = object_data.get("reason")
        dispute = PaymentDispute(
            payment_id=payment_row.id,
            dispute_id=dispute_id,
            amount=parsed_amount if parsed_amount is not None else 0,
            currency=reported_currency or payment_row.currency,
            reason=reason if isinstance(reason, str) else None,
        )
        db.add(dispute)
        return dispute
    if parsed_amount is not None:
        dispute.amount = parsed_amount
    if reported_currency is not None:
        dispute.currency = reported_currency
    return dispute


def _apply_dispute_event(db: Session, object_data: dict[str, Any]) -> dict[str, Any]:
    """
    Record a dispute of one of our charges (PaymentDispute, by dispute id)
    under the order's lock. While it is open the order is on hold for
    fulfilment (_has_open_dispute); formal disputes also block refunds while
    inquiries (warning_*) leave refunds open so a full refund can close the
    inquiry without a dispute fee. A closed dispute is final except for a
    Stripe "late win" reversal (lost -> won), which recomputes the order's
    payment_status from the ledger without that loss.
    """
    dispute_id = object_data.get("id")
    status = object_data.get("status")
    payment_intent_id = _object_id(object_data.get("payment_intent"))
    if (
        not isinstance(dispute_id, str)
        or not dispute_id
        or not isinstance(status, str)
        or not status
        or not payment_intent_id
    ):
        db.commit()
        return {"status": "processed", "applied": False}
    payment_row = db.scalars(
        select(Payment).where(Payment.payment_intent_id == payment_intent_id).limit(1)
    ).first()
    if payment_row is None:
        # Do not mark processed: the PaymentIntent may belong to an in-flight
        # Checkout attempt whose completion webhook has not landed yet, or to
        # an unrecorded charge. Roll back and let the retry pipeline handle it.
        db.rollback()
        raise DisputePaymentNotFound(dispute_id, payment_intent_id)

    order = db.scalars(
        select(Order).where(Order.id == payment_row.order_id).with_for_update().limit(1)
    ).first()
    assert order is not None, "payments.order_id is a non-null foreign key to orders"
    db.refresh(payment_row)
    existing = db.scalars(
        select(PaymentDispute).where(PaymentDispute.dispute_id == dispute_id).limit(1)
    ).first()
    if _should_ignore_dispute_update(existing, status):
        db.commit()
        return {"status": "processed", "applied": False}
    dispute = _upsert_dispute(db, payment_row, existing, dispute_id, object_data)
    # created and funds_withdrawn (and updated) report the same status for
    # one dispute: logged when the dispute is first seen or its status moves.
    status_changed = dispute.status is None or dispute.status != status  # type: ignore[redundant-expr]  # None on a dispute just created above
    dispute.status = status
    for column, value in _evidence_details(object_data).items():
        setattr(dispute, column, value)
    is_closed = status in DISPUTE_CLOSED_STATUSES
    if is_closed:
        dispute.closed_at = utc_now()
    if status_changed:
        logger.warning(
            "Dispute %s of payment %s (order %s) is %s%s",
            dispute_id, payment_row.id, order.id, status,
            "" if is_closed else ": order on hold, needs review",
        )
        if dispute.currency != payment_row.currency:
            logger.warning(
                "Dispute %s currency %s differs from payment %s (order %s) currency %s; "
                "excluding from same-currency ledger totals",
                dispute_id, dispute.currency, payment_row.id, order.id, payment_row.currency,
            )
    _settle_refunds(db, order, payment_row)
    order.updated_at = utc_now()
    db.commit()
    if is_closed:
        return {"status": "processed", "applied": True}
    return {"status": "processed", "applied": True, "requires_manual_review": True}
