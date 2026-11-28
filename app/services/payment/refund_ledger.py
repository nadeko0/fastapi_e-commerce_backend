import logging
from datetime import timedelta
from typing import Any

from fastapi import status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import utc_now
from app.core.errors import Problem, ProblemType
from app.core.idempotency import PROVIDER_IDEMPOTENCY_WINDOW_HOURS
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_ledger import (
    DISPUTE_CLOSED_STATUSES,
    DISPUTE_INQUIRY_STATUSES,
    PaymentDispute,
    PaymentRefund,
    RefundAttempt,
)
from app.schemas.order import PaymentStatus

# The name the code logged under before it moved: log filters and alerts keep matching.
logger = logging.getLogger("app.api.v1.orders")

# Refund.status values (Stripe: pending, requires_action, succeeded, failed,
# canceled) of a refund whose money is not going back to the customer.
# Final: a refund in one of them never changes again.
_REFUND_STATUSES_NOT_RETURNED = ("failed", "canceled")


def _apply_refund_object(db: Session, payment_row: Payment, refund_object: dict[str, Any]) -> bool:
    """
    Bring one recorded refund up to date with the provider's report of it.
    Returns True when the refund turned out not to return the money - it
    failed or was canceled after it had been recorded (Stripe: card
    refunds can fail days later, refund.failed): its amount is taken back
    out of amount_refunded, so the order is no longer refunded by it, and
    it is flagged for manual review, since the customer has to be refunded
    some other way. This used to go unnoticed: the order stayed refunded.
    A failed or canceled refund is final and stays as it is.
    """
    refund_id = refund_object.get("id")
    # Refund.status is nullable in Stripe's API reference.
    status = refund_object.get("status")
    if not isinstance(refund_id, str) or not isinstance(status, str):
        return False
    refund_row = db.scalars(
        select(PaymentRefund).where(PaymentRefund.refund_id == refund_id).limit(1)
    ).first()
    if refund_row is None:
        amount = refund_object.get("amount")
        if isinstance(amount, int) and not isinstance(amount, bool) and amount > 0:
            _record_refund(db, payment_row, refund_id, amount, status, source="provider")
        return False
    if refund_row.status in _REFUND_STATUSES_NOT_RETURNED:
        return False
    if refund_row.status == "succeeded" and status not in _REFUND_STATUSES_NOT_RETURNED:
        return False
    refund_row.status = status
    if status not in _REFUND_STATUSES_NOT_RETURNED:
        return False
    payment_row.amount_refunded -= refund_row.amount
    failure_reason = refund_object.get("failure_reason")
    refund_row.failure_reason = failure_reason if isinstance(failure_reason, str) else None
    refund_row.requires_manual_review = True
    logger.warning(
        "Refund %s of payment %s (order %s) is %s after it was recorded (%s): "
        "the customer was not refunded, needs manual review",
        refund_id, payment_row.id, payment_row.order_id, status, refund_row.failure_reason,
    )
    return True


def _record_refund(
    db: Session, payment_row: Payment, refund_id: str, amount: int, status: str, source: str
) -> PaymentRefund:
    """
    Record one provider refund of `payment_row`'s charge, once, and return
    its row. A refund already recorded (by id) is returned as it is; a new
    one is added, and its amount to payment_row.amount_refunded unless it
    has already failed. The caller holds the order's lock
    (_lock_order_and_reload) and commits.

    `source` says who made the refund. The webhook for a refund can be
    recorded before the /refund request that made it records its own row
    (the event is processed by a worker, concurrently): the row is then
    first recorded as "provider", and the admin's own call, which knows it
    made the refund, corrects it to "admin". A webhook never changes an
    existing row's source.
    """
    refund_row = db.scalars(
        select(PaymentRefund).where(PaymentRefund.refund_id == refund_id).limit(1)
    ).first()
    if refund_row is not None:
        if source == "admin":
            refund_row.source = "admin"
        return refund_row
    refund_row = PaymentRefund(
        payment_id=payment_row.id,
        refund_id=refund_id,
        amount=amount,
        currency=payment_row.currency,
        status=status,
        source=source,
    )
    db.add(refund_row)
    if status not in _REFUND_STATUSES_NOT_RETURNED:
        payment_row.amount_refunded += amount
    return refund_row


def _lost_dispute_amount(db: Session, payment_row: Payment) -> int:
    """Total cents lost to chargebacks on `payment_row` in the payment's currency."""
    return (db.scalar(
        select(func.coalesce(func.sum(PaymentDispute.amount), 0)).where(
            PaymentDispute.payment_id == payment_row.id,
            PaymentDispute.status == "lost",
            PaymentDispute.currency == payment_row.currency,
        )
    )) or 0


def _refundable_amount(db: Session, payment_row: Payment) -> int:
    """Cents still refundable on `payment_row`: charge minus recorded refunds
    and same-currency lost dispute amounts."""
    return payment_row.amount - payment_row.amount_refunded - _lost_dispute_amount(
        db, payment_row
    )


def _settle_refunds(db: Session, order: Order, payment_row: Payment) -> None:
    """
    The order's payment_status from the refunds and lost disputes of the
    charge that paid it: REFUNDED once succeeded refunds plus lost dispute
    amounts cover the charge, PAID otherwise. amount_refunded also counts
    refunds still pending (the money is on its way back, and may not be
    refunded twice), so those are taken out first. A charge flagged for
    manual review (a second charge) did not pay the order, and an order that
    is not paid or refunded is left alone.
    """
    if payment_row.requires_manual_review or order.payment_status not in (
        PaymentStatus.PAID, PaymentStatus.REFUNDED,
    ):
        return
    db.flush()
    not_completed = (db.scalar(
        select(func.coalesce(func.sum(PaymentRefund.amount), 0)).where(
            PaymentRefund.payment_id == payment_row.id,
            PaymentRefund.status.notin_(("succeeded", *_REFUND_STATUSES_NOT_RETURNED)),
        )
    )) or 0
    # A lost dispute counts only its disputed amount (a partial chargeback
    # leaves the order PAID and shrinks what remains to refund; if later
    # reversed to won it is no longer lost and the status is recomputed).
    returned = (
        payment_row.amount_refunded
        - not_completed
        + _lost_dispute_amount(db, payment_row)
    )
    order.payment_status = (
        PaymentStatus.REFUNDED if returned >= payment_row.amount else PaymentStatus.PAID
    )


def _has_open_dispute(
    db: Session,
    order_id: int,
    payment_id: int | None = None,
    *,
    include_inquiries: bool = True,
) -> bool:
    """Whether a charge of the order (or the given one) is disputed and the
    dispute has not closed. Set `include_inquiries=False` for refund checks:
    Stripe allows a full refund to close an inquiry without a dispute fee."""
    excluded = (
        DISPUTE_CLOSED_STATUSES
        if include_inquiries
        else (*DISPUTE_CLOSED_STATUSES, *DISPUTE_INQUIRY_STATUSES)
    )
    query = (
        select(PaymentDispute.id)
        .join(Payment)
        .where(
            Payment.order_id == order_id,
            PaymentDispute.status.notin_(excluded),
        )
    )
    if payment_id is not None:
        query = query.where(PaymentDispute.payment_id == payment_id)
    return db.scalars(query.limit(1)).first() is not None


def _refund_attempt_by_key(
    db: Session, payment_id: int, idempotency_key: str
) -> RefundAttempt | None:
    return db.scalars(
        select(RefundAttempt).where(
            RefundAttempt.payment_id == payment_id,
            RefundAttempt.idempotency_key == idempotency_key,
        ).limit(1)
    ).first()


def _prepare_refund_attempt(
    db: Session,
    payment_id: int,
    idempotency_key: str,
    amount: int | None,
    *,
    check_amount: bool = True,
    reload: tuple[Any, ...] = (),
) -> RefundAttempt:
    """Look up or record a RefundAttempt before calling the payment provider.

    Commits before returning so no database transaction or pooled connection is
    held across the provider HTTP call. On a concurrent insert race
    (IntegrityError), rolls back, reloads `reload` objects, re-reads the row,
    and continues as a retry. Refuses a mismatched amount (when `check_amount`)
    with 409 idempotency-key-in-use, and refuses an unresolved attempt older
    than PROVIDER_IDEMPOTENCY_WINDOW_HOURS with 409 payment-attempt-unresolved.
    """
    attempt = _refund_attempt_by_key(db, payment_id, idempotency_key)
    if attempt is None:
        attempt = RefundAttempt(
            payment_id=payment_id,
            idempotency_key=idempotency_key,
            amount=amount,
        )
        db.add(attempt)
        try:
            db.commit()
            return attempt
        except IntegrityError:
            db.rollback()
            for obj in reload:
                db.refresh(obj)
            attempt = _refund_attempt_by_key(db, payment_id, idempotency_key)
            if attempt is None:
                raise

    db.commit()
    if check_amount and attempt.amount != amount:
        raise Problem(
            status.HTTP_409_CONFLICT,
            type=ProblemType.IDEMPOTENCY_KEY_IN_USE,
            detail="Idempotency key already used with different refund parameters",
        )
    if (
        attempt.refund_id is None
        and attempt.created_at <= utc_now() - timedelta(hours=PROVIDER_IDEMPOTENCY_WINDOW_HOURS)
    ):
        raise Problem(
            status.HTTP_409_CONFLICT,
            type=ProblemType.PAYMENT_ATTEMPT_UNRESOLVED,
            detail=(
                "This refund request's outcome is not known and can no longer be retried "
                "with the payment provider; refund webhooks and reconciliation will settle it, "
                "please check the payment's refunds"
            ),
        )
    return attempt
