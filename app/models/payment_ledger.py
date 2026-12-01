"""
What happens to a charge after it succeeded: its refunds and its disputes,
one row per provider object (Stripe Refund re_..., Dispute du_...), keyed
by the provider's id so that the same object reported twice - by the
/refund call that created it and by its webhook, or by two webhooks - is
recorded once.

Payment.amount_refunded stays the running total the rest of the code
reads: the sum of this charge's refunds recorded here.
"""

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.clock import utc_now
from app.models.base import Base

if TYPE_CHECKING:
    from app.models.payment import Payment

# Dispute.status values of a dispute that is over; any other is open
# (Stripe: warning_needs_response, warning_under_review, needs_response,
# under_review, appeal_needs_response, appeal_under_review).
DISPUTE_CLOSED_STATUSES = ("won", "lost", "warning_closed", "prevented")
# Early-stage inquiries before a chargeback: they still hold order
# fulfillment, but Stripe allows a full refund to close them without a fee
# (https://docs.stripe.com/disputes/how-disputes-work).
DISPUTE_INQUIRY_STATUSES = ("warning_needs_response", "warning_under_review")

# The values below are Stripe's own (stripe-python 17.1.0, Refund.status,
# Dispute.status and Dispute.reason), stored as received. Stripe documents them
# as open sets, so the columns stay free text; these are the values published
# in the OpenAPI document.
REFUND_STATUSES = ("pending", "requires_action", "succeeded", "failed", "canceled")
# Who recorded the refund: an admin's /refund call, or an event/read from the provider.
REFUND_SOURCES = ("admin", "provider")
DISPUTE_STATUSES = (
    "warning_needs_response",
    "warning_under_review",
    "warning_closed",
    "needs_response",
    "under_review",
    # A chargeback being appealed (API 2026-09-30.endive and later, appeals
    # enabled in the Dashboard): still open, it ends won or lost.
    "appeal_needs_response",
    "appeal_under_review",
    "won",
    "lost",
    "prevented",
)
DISPUTE_REASONS = (
    "bank_cannot_process",
    "check_returned",
    "credit_not_processed",
    "customer_initiated",
    "debit_not_authorized",
    "duplicate",
    "fraudulent",
    "general",
    "incorrect_account_details",
    "insufficient_funds",
    "noncompliant",
    "product_not_received",
    "product_unacceptable",
    "subscription_canceled",
    "unrecognized",
)


class PaymentRefund(Base):
    __tablename__ = "payment_refunds"

    id: Mapped[int] = mapped_column(primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"))
    # The provider's Refund id (re_...).
    refund_id: Mapped[str] = mapped_column(unique=True)
    amount: Mapped[int]  # smallest currency unit
    currency: Mapped[str] = mapped_column(String(3))
    # Stripe's Refund.status as last reported: pending, requires_action,
    # succeeded, failed or canceled.
    status: Mapped[str]
    # "admin" for a refund made through POST /orders/{id}/refund,
    # "provider" for one first seen in a webhook (made in the Stripe
    # Dashboard, or by another integration).
    source: Mapped[str]
    failure_reason: Mapped[str | None]
    # Set when the refund failed or was canceled after it had been
    # recorded: the customer did not get this money back and a person has
    # to arrange it another way.
    requires_manual_review: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)

    payment: Mapped["Payment"] = relationship(back_populates="refunds")

    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_payment_refund_amount_positive"),
        Index("idx_payment_refund_payment_id", "payment_id"),
    )


class RefundAttempt(Base):
    """A refund request as it was sent to the provider, recorded before the
    call. Stripe keeps an idempotency key for at least 24 hours
    (https://docs.stripe.com/api/idempotent_requests); without a local
    record, a refund whose answer was lost could be sent again under the
    same key the next day and become a second refund. The row lets a retry
    reuse the exact amount sent first (Stripe compares the parameters of a
    reused key) and refuse a retry once the key may have expired."""

    __tablename__ = "refund_attempts"

    id: Mapped[int] = mapped_column(primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"))
    # The client's Idempotency-Key, as received (the provider key is derived
    # from it, see app/services/payment/attempts.py).
    idempotency_key: Mapped[str] = mapped_column(String(255))
    # The amount sent to the provider in the smallest currency unit, or None
    # when the request named no amount (the rest of the charge).
    amount: Mapped[int | None]
    # The provider's Refund id (re_...) once the provider answered with one.
    refund_id: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)

    __table_args__ = (
        UniqueConstraint("payment_id", "idempotency_key", name="uix_refund_attempt_payment_key"),
        CheckConstraint("amount IS NULL OR amount > 0", name="ck_refund_attempt_amount_positive"),
    )


class PaymentDispute(Base):
    __tablename__ = "payment_disputes"

    id: Mapped[int] = mapped_column(primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"))
    # The provider's Dispute id (du_...).
    dispute_id: Mapped[str] = mapped_column(unique=True)
    amount: Mapped[int]  # smallest currency unit
    currency: Mapped[str] = mapped_column(String(3))
    # Stripe's Dispute.status as last reported. Once it is one of
    # DISPUTE_CLOSED_STATUSES it no longer changes (except the rare Stripe
    # "late win" reversal from lost to won): a late, out-of-order event
    # for the dispute does not reopen it. An open status only moves forward
    # (app/services/payment/disputes.py, _OPEN_DISPUTE_RANK).
    status: Mapped[str]
    reason: Mapped[str | None]
    closed_at: Mapped[datetime | None]
    # Dispute.evidence_details as last reported; None until an event carries
    # it (disputes stored before migration 0c86df1cbf98).
    evidence_due_by: Mapped[datetime | None]
    evidence_has_evidence: Mapped[bool | None]
    evidence_past_due: Mapped[bool | None]
    evidence_submission_count: Mapped[int | None]
    # "manual", "smart_disputes" or "not_submitted" in API 2026-10-28.endive;
    # stored as reported, so a value Stripe adds later is kept too.
    evidence_submission_method: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)

    payment: Mapped["Payment"] = relationship(back_populates="disputes")

    __table_args__ = (
        CheckConstraint("amount >= 0", name="ck_payment_dispute_amount_non_negative"),
        Index("idx_payment_dispute_payment_id", "payment_id"),
    )


class PaymentFraudWarning(Base):
    """A Stripe Radar early fraud warning (radar.early_fraud_warning.*) on a
    charge: the card issuer reported the charge as likely fraud. Only
    recorded for an admin to act on (refund before a dispute arrives, or
    wait); the payment and the order are not changed and nothing is
    refunded automatically. Kept apart from Payment.requires_manual_review,
    which on a succeeded attempt means "this charge did not pay the order"
    and changes how refunds are settled."""

    __tablename__ = "payment_fraud_warnings"

    id: Mapped[int] = mapped_column(primary_key=True)
    payment_id: Mapped[int] = mapped_column(ForeignKey("payments.id"))
    # The provider's EarlyFraudWarning id (issfr_...).
    warning_id: Mapped[str]
    # As last reported, stored as reported (Stripe may add values):
    # card_never_received, fraudulent_card_application, made_with_counterfeit_card,
    # made_with_lost_card, made_with_stolen_card, misc, unauthorized_use_of_card.
    fraud_type: Mapped[str | None]
    # Stripe: true while the charge has no dispute and is not fully refunded.
    actionable: Mapped[bool | None]
    # EarlyFraudWarning.created.
    reported_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)

    payment: Mapped["Payment"] = relationship(back_populates="fraud_warnings")

    __table_args__ = (
        UniqueConstraint("warning_id", name="uix_payment_fraud_warning_id"),
        Index("idx_payment_fraud_warning_payment_id", "payment_id"),
    )
