"""Stripe Radar early fraud warning webhook handling."""

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.audit import audit
from app.models.payment import Payment
from app.models.payment_ledger import PaymentFraudWarning
from app.services.stripe_event_redaction import _object_id

# The name the code logged under before it moved: log filters and tests keep matching.
logger = logging.getLogger("app.services.stripe_events")

# radar.early_fraud_warning.*: what a card issuer reported about a charge
# (EarlyFraudWarning object: id, actionable, charge, created, fraud_type,
# payment_intent).
FRAUD_WARNING_EVENT_TYPES = (
    "radar.early_fraud_warning.created",
    "radar.early_fraud_warning.updated",
)


class FraudWarningPaymentNotFound(Exception):
    """A radar.early_fraud_warning.* event names a PaymentIntent that has no
    local Payment row yet. Retried with backoff so a fraud warning is never
    lost."""

    def __init__(self, warning_id: str, payment_intent_id: str) -> None:
        self.warning_id = warning_id
        self.payment_intent_id = payment_intent_id
        super().__init__(
            f"No local payment found for early fraud warning {warning_id} "
            f"(payment_intent {payment_intent_id})"
        )


def _boolean(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _reported_at(value: Any) -> datetime | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, UTC)
    return None


def apply_fraud_warning_event(
    db: Session, event_type: str, object_data: dict[str, Any]
) -> dict[str, Any]:
    """
    Record a Stripe Radar early fraud warning (PaymentFraudWarning, by
    warning id) against the payment it names. The warning is information for
    an admin only: the payment, the order and its refunds are not changed,
    and nothing is refunded automatically.
    """
    warning_id = object_data.get("id")
    charge_id = _object_id(object_data.get("charge"))
    if not isinstance(warning_id, str) or not warning_id:
        logger.error(
            "Early fraud warning event without an id (charge %s); nothing to apply", charge_id
        )
        db.commit()
        return {"status": "processed", "applied": False}
    payment_intent_id = _object_id(object_data.get("payment_intent"))
    if not payment_intent_id:
        logger.error(
            "Early fraud warning %s (charge %s) has no payment_intent; nothing to apply",
            warning_id, charge_id,
        )
        db.commit()
        return {"status": "processed", "applied": False}
    payment_row = db.scalars(
        select(Payment).where(Payment.payment_intent_id == payment_intent_id).limit(1)
    ).first()
    if payment_row is None:
        # Do not mark processed: the warning may arrive before the attempt
        # stores its provider id. Roll back and let the retry pipeline handle it.
        db.rollback()
        raise FraudWarningPaymentNotFound(warning_id, payment_intent_id)

    warning = db.scalars(
        select(PaymentFraudWarning)
        .where(PaymentFraudWarning.warning_id == warning_id)
        .with_for_update()
        .limit(1)
    ).first()
    fraud_type = object_data.get("fraud_type")
    actionable = _boolean(object_data.get("actionable"))
    if warning is None:
        warning = PaymentFraudWarning(payment_id=payment_row.id, warning_id=warning_id)
        db.add(warning)
    elif event_type == "radar.early_fraud_warning.created":
        # A created event is never newer than what is stored: Stripe sends it
        # first, and one delivered late (after an .updated, or retried after
        # losing a concurrent insert) must not put back the older values.
        db.commit()
        return {"status": "processed", "applied": False}
    warning.fraud_type = fraud_type if isinstance(fraud_type, str) else None
    warning.actionable = actionable
    warning.reported_at = _reported_at(object_data.get("created"))

    logger.warning(
        "Early fraud warning %s on payment %s (order %s): %s, actionable=%s",
        warning_id, payment_row.id, payment_row.order_id, warning.fraud_type, actionable,
    )
    audit(
        "payment.fraud_warning",
        level=logging.WARNING,
        payment_id=payment_row.id,
        order_id=payment_row.order_id,
        warning_id=warning_id,
        fraud_type=warning.fraud_type,
        actionable=actionable,
    )
    db.commit()
    return {"status": "processed", "applied": True}
