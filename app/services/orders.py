"""
Order state rules shared by the HTTP routes (app/api/v1/orders/) and the
Celery worker (app/tasks.py): which status transitions are allowed, and how
an order is cancelled with its stock returned.

Kept out of the router module so the worker can use the same code without
importing FastAPI routes, and so there is exactly one restock path: admin
cancellation, a customer cancelling their own unpaid order, and the expiry
of unpaid orders all go through cancel_order_and_restock.
"""

import logging
from datetime import timedelta

from sqlalchemy import and_, case, or_, select, update
from sqlalchemy.orm import Session, joinedload, selectinload

from app.core.clock import utc_now
from app.core.config import settings
from app.models.order import Order
from app.models.order_items import OrderItem
from app.models.payment import Payment
from app.models.product import Product, ProductVariant
from app.schemas.common import INT32_MAX
from app.schemas.order import OrderStatus, PaymentStatus
from app.services.payment.attempts import (
    _PENDING_INTENT_ID_PREFIX,
    _PENDING_ONE_CALL_ID_PREFIX,
)
from app.services.payment.exceptions import (
    CardError,
    InvalidRequestError,
    PaymentProviderError,
)
from app.services.payment.types import CheckoutSessionStatus, PaymentIntentStatus

logger = logging.getLogger(__name__)

ORDER_STATUS_TRANSITIONS: dict[str, set[OrderStatus]] = {
    OrderStatus.NEW: {OrderStatus.CONFIRMED, OrderStatus.CANCELLED},
    OrderStatus.CONFIRMED: {OrderStatus.PROCESSING, OrderStatus.CANCELLED},
    OrderStatus.PROCESSING: {OrderStatus.SENT, OrderStatus.CANCELLED},
    OrderStatus.SENT: {OrderStatus.DELIVERED, OrderStatus.CANCELLED},
    OrderStatus.DELIVERED: set(),
    OrderStatus.CANCELLED: set(),
}

# The statuses an order reaches only through payment (the payment code sets
# CONFIRMED) and that only a paid order is moved into by an admin: the only
# payment methods are card payments, there is no way to ship against an invoice
# or cash on delivery. Cancelling stays possible for an order in any payment
# state.
PAID_ONLY_STATUSES = frozenset({
    OrderStatus.CONFIRMED, OrderStatus.PROCESSING, OrderStatus.SENT, OrderStatus.DELIVERED,
})

# Order.payment_status values of an order nobody has paid for: what a
# customer may cancel themselves and what expires.
UNPAID_PAYMENT_STATUSES = frozenset({PaymentStatus.PENDING, PaymentStatus.FAILED})

# Everything OrderResponse reads off an order: its address, its lines, and
# each line's product and variant (variant_sku). On an AsyncSession a lazy
# load raises MissingGreenlet, so every query whose result is serialized
# carries these options.
ORDER_RESPONSE_LOADS = (
    joinedload(Order.shipping_address),
    selectinload(Order.items).joinedload(OrderItem.product),
    selectinload(Order.items).joinedload(OrderItem.variant),
)


# Ends the email the GDPR erasure (app/tasks.py) writes over the real one, and
# is how every later pass knows an erased account: stored, so not to be changed.
ANONYMISED_EMAIL_DOMAIN = "@deleted.invalid"


def is_anonymised_email(email: str | None) -> bool:
    """True if email is an anonymised placeholder created by GDPR erasure."""
    if not email:
        return False
    return email.endswith(ANONYMISED_EMAIL_DOMAIN)


def with_active_variants(product_ids):
    """Select: which of the products have an active variant. Such a product is
    sold by its variants only (a line without variant_id is refused, in the
    cart and at checkout); the parent's own price and stock are for a product
    without variants."""
    return (
        select(ProductVariant.product_id)
        .where(ProductVariant.product_id.in_(product_ids), ProductVariant.is_active)
        .distinct()
    )


def products_with_cached_stock(lines) -> list[int]:
    """
    Ids of the products whose detail (GET /products/{id}, cached in Redis)
    shows a stock count that a change to `lines` (pairs of product id and
    variant id, or None) moves: the plain lines. A variant line changes the
    variant's own stock, which the product detail does not show. Callers drop
    these cache entries after the transaction that changed the stock commits.

    The stock UPDATE also bumps the product's updated_at (the column's
    onupdate applies to it), and the ETag covers the stock it shows, so both
    change with the count.
    """
    return sorted({product_id for product_id, variant_id in lines if variant_id is None})


def is_valid_status_transition(old_status: str, new_status: OrderStatus) -> bool:
    return new_status in ORDER_STATUS_TRANSITIONS.get(old_status, set())


def is_unpaid_and_new(order: Order) -> bool:
    """Placed and not paid for: the only orders a customer may cancel
    themselves, and the only ones that expire."""
    return order.status == OrderStatus.NEW and order.payment_status in UNPAID_PAYMENT_STATUSES


# Payment.status values of an attempt whose outcome is not known yet, which may
# still charge: the request is still talking to the provider (or died doing
# so), the customer is in 3D Secure, or a Checkout Session has not been
# completed or expired. "unknown" is an attempt (/pay or /checkout-session)
# whose request to the provider timed out: the provider may or may not have
# carried it out, so it is neither failed nor still running, and only a retry
# with its own Idempotency-Key settles it.
LIVE_ATTEMPT_STATUSES = ("processing", "requires_action", "unknown")


def has_unclosable_payment_attempt(
    db: Session, order: Order, *, spare_new_sessions: bool = False
) -> bool:
    """True while an attempt of the order must be left alone: one sent to the
    provider less than PAYMENT_ATTEMPT_STALE_AFTER_MINUTES ago (it is being
    carried out, or the customer is in 3D Secure), or one whose answer never
    came, so there is no id to close it by, for CHECKOUT_SESSION_EXPIRE_MINUTES.
    Any other can be closed at the provider (close_attempts_at_provider)
    before the order is cancelled. An open Checkout Session can be expired at
    any time: a customer's own cancel does; with `spare_new_sessions` a recent
    one counts as well, for the expiry sweep, whose customer may be paying."""
    now = utc_now()
    recent = Payment.last_sent_at > now - timedelta(
        minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES)
    without_an_answer = and_(
        Payment.checkout_session_id.is_(None),
        Payment.payment_intent_id.like(f"{_PENDING_INTENT_ID_PREFIX}%"),
        Payment.created_at > now - timedelta(minutes=settings.CHECKOUT_SESSION_EXPIRE_MINUTES),
    )
    if not spare_new_sessions:
        recent = and_(recent, Payment.checkout_session_id.is_(None))
    return db.scalars(
        select(Payment.id).where(
            Payment.order_id == order.id,
            Payment.status.in_(LIVE_ATTEMPT_STATUSES),
            or_(recent, without_an_answer),
        ).limit(1)
    ).first() is not None


def open_payment_attempts(
    db: Session, order_id: int, except_payment_id: int | None = None
) -> list[tuple[str | None, str]]:
    """(checkout_session_id, payment_intent_id) of the order's attempts that
    can still be paid, for close_attempts_at_provider: those whose outcome is
    not known yet, and declined ones not known to be closed (they keep their
    client_secret until then), whose PaymentIntent takes another card."""
    query = select(Payment.checkout_session_id, Payment.payment_intent_id).where(
        Payment.order_id == order_id,
        or_(
            Payment.status.in_(LIVE_ATTEMPT_STATUSES),
            and_(Payment.status == "failed", Payment.client_secret.is_not(None)),
        ),
    )
    if except_payment_id is not None:
        query = query.where(Payment.id != except_payment_id)
    return [(row[0], row[1]) for row in db.execute(query)]


def close_attempts_at_provider(provider, attempts) -> bool:
    """Make these attempts unpayable: a Checkout Session is expired, a
    PaymentIntent cancelled. False when one of them is not known to be
    closed: the provider could not be asked, or it refused and the attempt
    is not expired or canceled at the provider - it was paid (a webhook
    that is late or failed), or is being paid. Treating every refusal as
    closed let the expiry sweep cancel and restock an order its customer
    had paid for."""
    closed = True
    for session_id, intent_id in attempts:
        attempt = session_id or intent_id
        try:
            if session_id:
                provider.expire_checkout_session(session_id)
            elif not intent_id.startswith(_PENDING_INTENT_ID_PREFIX):
                provider.cancel_payment_intent(intent_id)
            elif intent_id.startswith(_PENDING_ONE_CALL_ID_PREFIX):
                # Nothing to ask about without an id, yet Stripe may have
                # charged. Not False: the order would hold its stock for ever.
                logger.warning(
                    "Attempt %s never got an answer from the provider and may have been "
                    "charged; its webhook or the reconciliation reports it", attempt,
                )
        except (CardError, InvalidRequestError) as e:
            if e.code == "resource_missing":
                # Unknown to the provider (another account's or mode's keys):
                # nothing there can be paid.
                logger.info("Attempt %s is unknown to the provider: %s", attempt, e)
                continue
            try:
                if session_id:
                    gone = (provider.retrieve_checkout_session(session_id).status
                            == CheckoutSessionStatus.EXPIRED)
                else:
                    gone = (provider.retrieve_payment_intent(intent_id).status
                            == PaymentIntentStatus.CANCELED)
            except PaymentProviderError as read_error:
                logger.warning("Attempt %s was not closed (%s) and could not be read: %s",
                               attempt, e, read_error)
                closed = False
                continue
            if gone:
                logger.info("Attempt %s was already closed: %s", attempt, e)
            else:
                logger.warning("Attempt %s was not closed, it is paid or being paid: %s",
                               attempt, e)
                closed = False
        except PaymentProviderError as e:
            logger.warning("Attempt %s could not be closed: %s", attempt, e)
            closed = False
    return closed


def close_leftover_attempts(db: Session, provider) -> None:
    """Close the attempts still open on orders that are paid or cancelled. The
    request that settled the order does so after its answer, in the memory of
    its process: this makes up for one that was lost with it, or that Stripe
    did not answer. The webhook about the closing ends the attempt; without
    one it is asked again for a day."""
    now = utc_now()
    order_ids = list(db.scalars(
        select(Payment.order_id)
        .join(Order, Order.id == Payment.order_id)
        .where(
            Payment.status.in_(LIVE_ATTEMPT_STATUSES),
            Payment.last_sent_at < now - timedelta(minutes=settings.PAYMENT_ATTEMPT_STALE_AFTER_MINUTES),
            Payment.last_sent_at > now - timedelta(days=1),
            or_(
                Order.status == OrderStatus.CANCELLED,
                Order.payment_status.in_((PaymentStatus.PAID, PaymentStatus.REFUNDED)),
            ),
        )
        .distinct()
        .limit(20)
    ))
    attempts = [attempt for order_id in order_ids for attempt in open_payment_attempts(db, order_id)]
    db.commit()  # no transaction is held open while Stripe answers
    close_attempts_at_provider(provider, attempts)


def lock_stock_rows(db: Session, lines) -> None:
    """
    Take the row locks of every stock row the `lines` (pairs of product id
    and variant id, or None) are about to change, in one fixed order: the
    products by id, then the variants by id. Two transactions that change
    the same rows in different orders (carts {A, B} and {B, A}) would
    otherwise each hold one row and wait for the other's, and PostgreSQL
    aborts one of them with a deadlock (SQLSTATE 40P01). PostgreSQL docs,
    "Explicit Locking", Deadlocks: "the best defense against deadlocks is
    generally to avoid them by being certain that all applications using a
    database acquire locks on multiple objects in a consistent order."

    A variant line changes the variant's own stock only, a plain line the
    product's. Call it before the first stock UPDATE of the transaction;
    the UPDATEs themselves may then run in any order. SQLite ignores the
    lock, and with it the order.

    FOR NO KEY UPDATE (key_share=True), not FOR UPDATE: it still serialises
    the stock writers, but does not conflict with the FOR KEY SHARE that the
    order_items foreign-key check takes on a variant line's product at
    commit. With FOR UPDATE that implicit lock came after the variant locks
    (products -> variants -> products) and deadlocked a checkout of a
    variant against a cart or cancel holding the same product as a plain
    line. The stock UPDATEs never change a key column.
    """
    product_ids = sorted({product_id for product_id, variant_id in lines if variant_id is None})
    variant_ids = sorted({variant_id for _, variant_id in lines if variant_id is not None})
    db.execute(
        select(Product.id)
        .where(Product.id.in_(product_ids))
        .order_by(Product.id)
        .with_for_update(key_share=True)
    ).all()
    db.execute(
        select(ProductVariant.id)
        .where(ProductVariant.id.in_(variant_ids))
        .order_by(ProductVariant.id)
        .with_for_update(key_share=True)
    ).all()


def _restocked(column, quantity: int):
    """`column + quantity`, capped at the largest stock the API accepts
    (Int32Max). An admin may set a stock to 2147483647 while orders still
    hold units of it; adding them back unchecked overflowed the INTEGER
    column on PostgreSQL (NumericValueOutOfRange: the cancel answered 500 and
    the expiry sweep stopped) and left an unreadable value on SQLite. The
    comparison is written so that nothing overflows while it is computed."""
    return case((column > INT32_MAX - quantity, INT32_MAX), else_=column + quantity)


def cancel_order_and_restock(db: Session, order: Order) -> bool:
    """
    Move `order` to cancelled and put every line's quantity back into the
    stock create_order took it from: the variant's own stock_quantity for
    a variant line, the product's otherwise (the two are independent
    counters). Without this, every cancelled order would leak its quantity
    out of stock_quantity forever.

    An order already sent returns nothing: its goods are with the carrier or
    the customer, and would be sold again while they are not in the shop. An
    admin puts them back into stock when the parcel is back.

    Returns False, changing nothing, when the order cannot be cancelled
    from its current status - in particular when it already is cancelled,
    which is what keeps stock from being returned twice. That check is only
    sound if the caller has locked the order row (SELECT ... FOR UPDATE)
    before reading its status: two cancellations reading "new" at the same
    time would otherwise both restock. The caller commits.
    """
    if not is_valid_status_transition(order.status, OrderStatus.CANCELLED):
        return False

    was_sent = order.status == OrderStatus.SENT
    order.status = OrderStatus.CANCELLED
    order.updated_at = utc_now()
    if was_sent:
        return True
    # Relative UPDATEs (stock = stock + n), not read-modify-write on the ORM
    # objects: concurrent checkouts decrement the same rows. The rows are
    # locked in the order create_order locks them first.
    lock_stock_rows(db, [(item.product_id, item.variant_id) for item in order.items])
    for item in order.items:
        if item.variant_id is not None:
            db.execute(
                update(ProductVariant)
                .where(ProductVariant.id == item.variant_id)
                .values({ProductVariant.stock_quantity: _restocked(ProductVariant.stock_quantity, item.quantity)})
                .execution_options(synchronize_session=False)
            )
        else:
            db.execute(
                update(Product)
                .where(Product.id == item.product_id)
                .values({Product.stock_quantity: _restocked(Product.stock_quantity, item.quantity)})
                .execution_options(synchronize_session=False)
            )
    return True


def clear_expired_idempotency_keys(db: Session, batch_size: int = 100) -> int:
    """
    Expires the Idempotency-Keys of orders older than IDEMPOTENCY_KEY_TTL_HOURS
    (draft-ietf-httpapi-idempotency-key-header-09, section 2.3). The key and
    its fingerprint are set to NULL; the unique index on (user, key) then
    accepts the same value again, as a new key. Nothing is deleted and
    updated_at is left as it was (expiring a key is not a change of the order).

    Done by clearing, not by comparing created_at at lookup time, because the
    unique index would still refuse a second row under the old value.

    Only ORDER keys expire: POST /orders sends nothing to a provider. The key
    of a payment attempt (/pay, /checkout-session) is never cleared: Stripe
    keeps keys for at least 24 hours (and may keep them longer, or prune them
    after 24 hours), so a new local attempt under a cleared key could collide
    with the unique payment_intent_id; unresolved attempts stop retrying at
    Stripe after 23 hours in the routes instead. The sweep is daily, so an
    order key lives up to the TTL plus a day; it is never shorter.
    Idempotent; commits per batch of `batch_size` rows.

    Returns the number of keys cleared.
    """
    cutoff = utc_now() - timedelta(hours=settings.IDEMPOTENCY_KEY_TTL_HOURS)
    cleared = 0
    while True:
        ids = db.execute(
            select(Order.id).where(
                Order.idempotency_key.isnot(None),
                Order.created_at < cutoff,
            ).order_by(Order.id).limit(batch_size)
        ).scalars().all()
        if not ids:
            break
        db.execute(
            update(Order).where(Order.id.in_(ids)).values(
                idempotency_key=None,
                idempotency_fingerprint=None,
                updated_at=Order.updated_at,
            )
        )
        db.commit()
        cleared += len(ids)
    logger.info("Idempotency sweep cleared %d expired key(s)", cleared)
    return cleared
