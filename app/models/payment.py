from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    and_,
    func,
    select,
)
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from app.core.clock import utc_now
from app.models.base import Base
from app.models.payment_ledger import PaymentDispute

if TYPE_CHECKING:
    from app.models.order import Order
    from app.models.payment_discrepancy import PaymentDiscrepancy
    from app.models.payment_ledger import PaymentDispute, PaymentFraudWarning, PaymentRefund


# Payment.status values, every one the code ever writes (app/api/v1/orders/,
# app/services/stripe_events.py): the vocabulary the OpenAPI document
# publishes, and what ck_payment_attempt_status lets into the column.
#   processing       the provider is being asked (the row is written first)
#   unknown          the provider did not answer in time; it may or may not have acted
#   requires_action  3D Secure / SCA is pending
#   succeeded        paid
#   failed           declined, canceled or expired
PAYMENT_STATUSES = ("processing", "requires_action", "unknown", "succeeded", "failed")


class Payment(Base):
    """
    One row per payment *attempt* against an order (not one row per order -
    a declined attempt followed by a successful retry is two rows). Amounts
    are stored as integers in the smallest currency unit (cents), matching
    the Stripe PaymentIntent they mirror - never Decimal dollars.
    """

    __tablename__ = "payments"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    provider: Mapped[str] = mapped_column(default="stripe")
    payment_intent_id: Mapped[str] = mapped_column(unique=True, index=True)
    # Client-supplied Idempotency-Key header for this payment attempt.
    # Unique per order: replaying the same key for the same order must
    # return the original attempt instead of creating a new PaymentIntent.
    idempotency_key: Mapped[str | None]
    # SHA-256 of the request that carried the key (app/core/idempotency.py);
    # NULL for attempts stored before it existed, which replay without a check.
    idempotency_fingerprint: Mapped[str | None] = mapped_column(String(64))
    amount: Mapped[int]  # smallest currency unit
    amount_refunded: Mapped[int] = mapped_column(default=0)
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[str] = mapped_column(default="processing")
    client_secret: Mapped[str | None]
    # Set only for the Checkout Session flow (create_checkout_session) - a
    # second, independent way to pay this attempt, distinct from the
    # PaymentIntent-based /pay flow above. NULL for every /pay attempt.
    # Unique (not composite with order_id) because Stripe session ids are
    # already globally unique - mirrors payment_intent_id's own uniqueness.
    checkout_session_id: Mapped[str | None] = mapped_column(unique=True, index=True)
    checkout_session_url: Mapped[str | None]
    # Set when a webhook reports an outcome that conflicts with the current
    # order state (e.g. "succeeded" for an order already cancelled) - the
    # payment record is kept truthful but the order is NOT silently
    # overridden; this flag marks the row for manual reconciliation.
    # The flag is never cleared: on a succeeded attempt it is what says "this
    # charge did not pay the order" (_settle_refunds, the order's /refund).
    # Whether a person still has to act is review_open.
    requires_manual_review: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)
    # When the reconciliation last compared this payment with the provider
    # (app/services/reconciliation.py); NULL: never. Each run takes the
    # least recently compared first.
    reconciled_at: Mapped[datetime | None]
    # When an attempt whose outcome was unknown was last sent to the provider
    # again; NULL: never.
    retried_at: Mapped[datetime | None]

    @hybrid_property
    def last_sent_at(self) -> datetime:
        """When the attempt was last given to the provider: what decides how
        long it keeps another attempt for the order from starting."""
        return self.retried_at or self.created_at

    @last_sent_at.inplace.expression
    @classmethod
    def _last_sent_at_expression(cls) -> ColumnElement[datetime]:
        return func.coalesce(cls.retried_at, cls.created_at)

    @hybrid_property
    def review_open(self) -> bool:
        """Flagged and not yet fully refunded (including same-currency lost
        disputes): the review still needs a person. This is what the API
        publishes as requires_manual_review."""
        lost = sum(
            d.amount for d in self.disputes
            if d.status == "lost" and d.currency == self.currency
        )
        return self.requires_manual_review and self.amount_refunded + lost < self.amount

    @review_open.inplace.expression
    @classmethod
    def _review_open_expression(cls) -> ColumnElement[bool]:
        lost = PaymentDispute.__table__.alias("lost_disputes_review")
        lost_amount = (
            select(func.coalesce(func.sum(lost.c.amount), 0))
            .where(
                lost.c.payment_id == cls.id,
                lost.c.status == "lost",
                lost.c.currency == cls.currency,
            )
            .correlate_except(lost)
            .scalar_subquery()
        )
        return and_(cls.requires_manual_review, cls.amount_refunded + lost_amount < cls.amount)

    order: Mapped["Order"] = relationship(back_populates="payments")
    discrepancies: Mapped[list["PaymentDiscrepancy"]] = relationship(back_populates="payment")
    refunds: Mapped[list["PaymentRefund"]] = relationship(back_populates="payment")
    disputes: Mapped[list["PaymentDispute"]] = relationship(back_populates="payment")
    fraud_warnings: Mapped[list["PaymentFraudWarning"]] = relationship(
        back_populates="payment", order_by="PaymentFraudWarning.id"
    )

    __table_args__ = (
        # See Product.__table_args__. amount >= 0 rather than > 0: the row
        # is written before the provider is asked, and the provider is what
        # turns down a zero amount (with a 4xx, not a database error).
        CheckConstraint("amount >= 0", name="ck_payment_amount_non_negative"),
        CheckConstraint("amount_refunded >= 0", name="ck_payment_refunded_non_negative"),
        CheckConstraint("amount_refunded <= amount", name="ck_payment_refunded_within_amount"),
        # Not ck_payment_status: that is the name of orders.payment_status's.
        CheckConstraint(f"status IN {PAYMENT_STATUSES}", name="ck_payment_attempt_status"),
        # Also the index of the lookups by order_id.
        UniqueConstraint(
            "order_id", "idempotency_key", name="uix_payment_order_idempotency_key"
        ),
    )


# WebhookEvent.status values. An event is stored as "received" by the webhook
# route and applied later by the process_stripe_event task:
#   received   stored, not applied yet
#   processing a worker holds the event right now. The claim is the row lock
#              (SELECT ... FOR UPDATE SKIP LOCKED) of the worker's open
#              transaction, which also carries the state changes, so this
#              value is never committed: a crash rolls everything back and
#              leaves the event as it was. Part of the vocabulary for
#              readers of the column (and for a future claim that is
#              committed first).
#   processed  applied (or acknowledged as nothing to apply)
#   retrying   an attempt failed, or the event overtook its payment attempt;
#              the task retries it with a backoff
#   failed     out of retries; an admin can replay it
WEBHOOK_EVENT_RECEIVED = "received"
WEBHOOK_EVENT_PROCESSING = "processing"
WEBHOOK_EVENT_PROCESSED = "processed"
WEBHOOK_EVENT_RETRYING = "retrying"
WEBHOOK_EVENT_FAILED = "failed"
WEBHOOK_EVENT_STATUSES = (
    WEBHOOK_EVENT_RECEIVED,
    WEBHOOK_EVENT_PROCESSING,
    WEBHOOK_EVENT_PROCESSED,
    WEBHOOK_EVENT_RETRYING,
    WEBHOOK_EVENT_FAILED,
)


class WebhookEvent(Base):
    """
    Every Stripe webhook event the route accepted, stored with its payload
    before anything is applied. Stripe guarantees at-least-once delivery and
    retries for up to 72 hours, so the unique constraint on event_id is the
    idempotency guard: a duplicate delivery is answered without being stored
    or applied again. The route only stores and enqueues; the
    process_stripe_event task applies the event and marks it processed in
    the same transaction as what it changed.
    """

    __tablename__ = "webhook_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(unique=True, index=True)
    event_type: Mapped[str]
    # The event as JSON text (id, type, created, data). NULL only for
    # processed ones: applied long ago (drop_old_payloads), or recorded before
    # events were stored.
    payload: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(default=WEBHOOK_EVENT_RECEIVED)
    # Attempts that did not apply the event (an error, or an event that
    # overtook its payment attempt).
    attempts: Mapped[int] = mapped_column(default=0)
    last_error: Mapped[str | None] = mapped_column(Text)
    processed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)

    __table_args__ = (
        # The sweeper looks for old events still received or retrying, and
        # the admin list filters by status, newest first.
        Index("idx_webhook_event_status_updated", "status", "updated_at"),
    )
