import logging
from collections import Counter
from datetime import timedelta
from decimal import Decimal
from typing import Annotated, NamedTuple

from fastapi import (
    BackgroundTasks,
    Body,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.orders._create import (
    _created_order,
    _drop_product_details,
    _load_order_for_response,
    _order_by_idempotency_key,
)
from app.api.v1.orders._router import router
from app.core.clock import utc_now
from app.core.config import settings
from app.core.currencies import MINIMUM_CHARGE
from app.core.dependencies import Cache, CurrentUser, DbSession
from app.core.errors import Problem, ProblemType
from app.core.idempotency import (
    ensure_same_request,
    order_key_header_description,
    request_fingerprint,
)
from app.core.openapi import LOCATION_HEADER
from app.models.address import Address
from app.models.order import Order
from app.models.order_items import OrderItem
from app.models.product import Product, ProductVariant
from app.models.user import User
from app.schemas.common import Cart, CartItem, cart_unit_price
from app.schemas.order import (
    ORDER_TOTAL_MAX,
    OrderCreate,
    OrderResponse,
    OrderStatus,
    PaymentStatus,
)
from app.services.email import send_order_received_email
from app.services.orders import (
    UNPAID_PAYMENT_STATUSES,
    lock_stock_rows,
    products_with_cached_stock,
    with_active_variants,
)

# The name the module had before the orders package split: log filters and
# alerts keep matching.
logger = logging.getLogger("app.api.v1.orders")


@router.post(
    "",
    response_model=OrderResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        201: {
            "description": "Order created; Location is its URL. A replay of the same "
                           "Idempotency-Key answers the same 201 and Location.",
            "headers": LOCATION_HEADER,
        },
        400: {"description": "Cart is empty, profile incomplete (full name and phone are required), "
                             "or the Idempotency-Key header is missing or malformed"},
        403: {"description": "Email verification required before placing orders"},
        404: {"description": "Shipping address not found (it must be an active address of the current user)"},
        409: {"description": "A cart item is out of stock (insufficient-stock) or no longer on sale, a product "
                             "with variants was added without a variant, the cart has already been "
                             "ordered (another request got there first), or the user already holds "
                             "MAX_PENDING_ORDERS_PER_USER (10 by default) unpaid orders, or would hold more "
                             "than MAX_UNPAID_UNITS_PER_PRODUCT (20 by default) units of a product in them: "
                             "pay for or cancel one first"},
        422: {"description": "The key was already used with a different shipping_address_id, "
                             "or the order total is above 21,474,836.47 or below the payment "
                             "provider's minimum charge for the store currency (MINIMUM_CHARGE: "
                             "0.50 USD, 0.50 EUR, 0.30 GBP and others)"},
        503: {"description": "The cart store is unavailable (Retry-After: 5), or the server is at capacity"},
    },
)
async def create_order(
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    current_user: CurrentUser,
    db: DbSession,
    redis: Cache,
    # Required, not optional. Placing an order is the one request in this API
    # that must never be applied twice, and the client is the only party that
    # knows whether two requests are one attempt retried or two purchases:
    # a timeout, a double click and a second browser tab all look the same
    # from here. While the header was optional, a request without it that was
    # retried after its response was lost created a second order from
    # whatever was still in the cart. Generate one key (a UUID) per checkout
    # attempt and resend the same key on every retry of that attempt.
    idempotency_key: Annotated[str, Header(
        alias="Idempotency-Key", min_length=8, max_length=255,
        description=order_key_header_description(),
    )],
    body: Annotated[OrderCreate, Body()],
):
    """Create an order from the current user's cart, decrementing stock atomically.

    Requires an `Idempotency-Key` header. Repeating a request with a key
    already used by this user returns the order created the first time;
    a key already used with a different `shipping_address_id` is answered 422.
    The answer to a replay is the first one, 201 and Location included.

    Rules: the account needs a verified email, a full name and a phone
    number. The shipping address must be an active address of the user. The
    order is built from the whole cart and takes its stock at once; the cart
    lines it was built from are removed. The total must not exceed
    21,474,836.47 and must reach the payment provider's minimum charge for
    the store currency (0.50 for USD, 0.50 EUR, 0.30 GBP and others). A user
    can hold at most MAX_PENDING_ORDERS_PER_USER (10 by default) unpaid
    orders, with at most MAX_UNPAID_UNITS_PER_PRODUCT (20 by default) units
    of one product in them, and gets 429 once MAX_LAPSED_ORDERS_PER_DAY (10
    by default) orders placed within 24 hours were cancelled unpaid. An unpaid order is cancelled, and its stock returned,
    UNPAID_ORDER_EXPIRE_MINUTES (30 by default) after it was placed. This
    route is limited per user by RATE_LIMIT_CHECKOUT (10/minute by default).
    """

    shipping_address_id = body.shipping_address_id

    _check_customer(current_user)

    # A retried checkout request (e.g. client timeout + retry, double-click)
    # with the same key returns the order already created instead of
    # double-charging stock/placing a duplicate order.
    # What defines this request is the address: the cart is server state, and
    # a replay returns the order the first request built from it.
    fingerprint = request_fingerprint(
        operation="create_order", shipping_address_id=shipping_address_id
    )
    existing = await _order_by_idempotency_key(db, current_user.id, idempotency_key)
    if existing:
        ensure_same_request(existing.idempotency_fingerprint, fingerprint)
        return _created_order(request, response, existing)

    await db.commit()  # no transaction stays open while Redis is asked
    try:
        cart = await redis.get_cart(current_user.id)
    except RedisError as e:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Cart is temporarily unavailable, please retry",
            headers={"Retry-After": "5"},
        ) from e
    if not cart or not cart.items:
        # A retry that overtook its first request: the key was not found
        # above because the first one had not committed yet, and it has since
        # committed and emptied the cart. The answer is its order, not 400.
        existing = await _order_by_idempotency_key(db, current_user.id, idempotency_key)
        if existing:
            ensure_same_request(existing.idempotency_fingerprint, fingerprint)
            return _created_order(request, response, existing)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cart is empty"
        )

    # One order placement per user at a time, until this transaction ends:
    # requests with different keys used to read the same cart and the same
    # count of unpaid orders, and each placed an order (eight orders from one
    # cart, past the cap). FOR NO KEY UPDATE: the foreign-key checks of rows
    # referencing the user (FOR KEY SHARE) are not held up.
    if not await db.scalar(
        select(User.is_active).where(User.id == current_user.id).with_for_update(key_share=True)
    ):
        # Erased or switched off since the request was authenticated.
        raise Problem(
            status.HTTP_403_FORBIDDEN, type=ProblemType.ACCOUNT_INACTIVE, detail="Inactive user",
        )

    # The request that held the lock before may have ordered this very cart:
    # it empties it in Redis only after its commit.
    ordered = await db.scalar(
        select(Order.idempotency_key).where(
            Order.user_id == current_user.id,
            Order.cart_updated_at == cart.updated_at,
            Order.status != OrderStatus.CANCELLED,
        ).limit(1)
    )
    if ordered == idempotency_key:
        existing = await _order_by_idempotency_key(db, current_user.id, idempotency_key)
        assert existing is not None, "the key was just read from the user's order"
        ensure_same_request(existing.idempotency_fingerprint, fingerprint)
        return _created_order(request, response, existing)
    if ordered is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This cart has already been ordered; change it to place another order",
        )

    await _check_pending_order_limit(db, current_user.id)
    await _check_lapsed_order_limit(db, current_user.id)
    await _check_units_held(db, current_user.id, cart)

    address = await _shipping_address(db, current_user.id, shipping_address_id)

    order = Order(
        user_id=current_user.id,
        status=OrderStatus.NEW,
        payment_status=PaymentStatus.PENDING,
        shipping_address_id=shipping_address_id,
        ship_to_name=current_user.full_name,
        ship_to_phone=current_user.phone,
        ship_to_street=address.street,
        ship_to_city=address.city,
        ship_to_state=address.state,
        ship_to_postal_code=address.postal_code,
        ship_to_country=address.country,
        ship_to_address_type=address.address_type,
        ship_to_delivery_phone=address.delivery_phone,
        ship_to_delivery_instructions=address.delivery_instructions,
        idempotency_key=idempotency_key,
        idempotency_fingerprint=fingerprint,
        cart_updated_at=cart.updated_at,
        total_amount=Decimal('0.00'),
        currency=settings.STORE_CURRENCY,
    )
    db.add(order)
    # Flush (not commit) to populate order.id from the DB's autoincrement
    # before it's used as OrderItem.order_id below - without this, order.id
    # is still None at this point (session autoflush is off) and every
    # OrderItem insert fails its NOT NULL constraint. Pre-existing bug,
    # never caught because no prior test exercised order creation
    # end-to-end; surfaced while adding payment tests that need real orders.
    #
    # This INSERT is also where two concurrent requests with the same key
    # meet: both passed the pre-check above, and the unique index
    # (uix_order_user_idempotency_key) fails the second one here, not at
    # the commit below. Only the commit used to be guarded, so the loser of
    # that race answered 500 instead of the order the winner created.
    try:
        await db.flush()
    except IntegrityError:
        # The rollback expires every loaded object (expire_on_commit does not
        # cover it), and an expired attribute cannot be read back on an
        # AsyncSession: only current_user (detached, so not expired) and the
        # header value are used below.
        await db.rollback()
        existing = await _order_by_idempotency_key(db, current_user.id, idempotency_key)
        if existing:
            ensure_same_request(existing.idempotency_fingerprint, fingerprint)
            return _created_order(request, response, existing)
        # Only the key's unique index can fail a bare order INSERT (its
        # foreign keys were just read and nothing deletes orders' users or
        # addresses mid-request); re-raised rather than mistaken for a
        # replay if that ever changes.
        raise  # pragma: no cover

    # Every stock row the lines below change is locked up front, in one
    # order, so that checkouts and cancellations touching the same products
    # in different orders cannot deadlock. The loop stays in cart order: the
    # line reported as short, and the totals, are the same as before.
    await db.run_sync(
        lock_stock_rows, [(item.product_id, item.variant_id) for item in cart.items.values()]
    )

    sold = await _load_sold(db, list(cart.items.values()))
    total_amount = Decimal('0.00')
    for item in cart.items.values():
        total_amount += await _add_order_line(db, order, item, sold)

    await _check_order_total(db, order, total_amount)
    order.total_amount = total_amount
    await db.commit()
    await _drop_product_details(redis, products_with_cached_stock(
        [(item.product_id, item.variant_id) for item in cart.items.values()]
    ))

    # Read back with get_order's eager options: OrderResponse reads the
    # address, the lines, their products and variants (and the columns the
    # INSERT left to the database), none of which can be lazy-loaded on an
    # AsyncSession. populate_existing refreshes the instance the session
    # already holds.
    order = await _load_order_for_response(db, order.id)

    # Take out of the cart only what this order was built from, not the
    # whole key: deleting it here also discarded anything added between
    # the read at the top and this point, without it having been ordered.
    # The order is already committed, so a Redis failure cannot fail the
    # request - but the ordered lines are then still in the cart. A retry of
    # this request carries the same Idempotency-Key and gets this order
    # back; a new checkout is refused until the cart is changed, and then
    # orders what is still in it. Logged with the order id so that case can
    # be found.
    if not await redis.remove_ordered_items_atomic(current_user.id, cart):
        logger.error(
            "Order %s committed but its items could not be removed from user %s's cart",
            order.id, current_user.id,
        )


    background_tasks.add_task(
        send_order_received_email,
        current_user.email,
        OrderResponse.model_validate(order)
    )

    return _created_order(request, response, order)


def _check_customer(user: User) -> None:
    """Verify that the customer has a verified email, full name, and phone."""
    if not user.is_email_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email verification required before placing orders"
        )

    if not user.full_name or not user.phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Complete profile information (full name and phone) required for placing orders"
        )


async def _check_pending_order_limit(db: AsyncSession, user_id: int) -> None:
    """Enforce the unpaid pending order limit per user."""
    # Unpaid orders hold stock until paid, cancelled or expired; one account
    # cannot hold more than the cap at once.
    pending_orders = (await db.scalar(
        select(func.count()).select_from(Order).where(
            Order.user_id == user_id,
            Order.status == OrderStatus.NEW,
            Order.payment_status.in_([s.value for s in UNPAID_PAYMENT_STATUSES]),
        )
    )) or 0
    if pending_orders >= settings.MAX_PENDING_ORDERS_PER_USER:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Too many unpaid orders ({settings.MAX_PENDING_ORDERS_PER_USER} allowed): "
                "pay for or cancel one before placing another"
            ),
        )


async def _check_lapsed_order_limit(db: AsyncSession, user_id: int) -> None:
    """429 for a user with MAX_LAPSED_ORDERS_PER_DAY orders placed within 24
    hours that were cancelled unpaid, by the expiry or by the user."""
    day = timedelta(days=1)
    oldest_counted = await db.scalar(
        select(Order.created_at)
        .where(
            Order.user_id == user_id,
            Order.status == OrderStatus.CANCELLED,
            Order.payment_status.in_([s.value for s in UNPAID_PAYMENT_STATUSES]),
            Order.created_at > utc_now() - day,
        )
        .order_by(Order.created_at.desc())
        .offset(settings.MAX_LAPSED_ORDERS_PER_DAY - 1)
        .limit(1)
    )
    if oldest_counted is not None:
        raise Problem(
            status.HTTP_429_TOO_MANY_REQUESTS,
            type=ProblemType.RATE_LIMITED,
            detail="Too many orders were placed and not paid; try again later",
            retry_after=int((oldest_counted + day - utc_now()).total_seconds()) + 1,
        )


async def _check_units_held(db: AsyncSession, user_id: int, cart: Cart) -> None:
    """409 when this cart would leave the user holding more than
    MAX_UNPAID_UNITS_PER_PRODUCT units of a product in unpaid orders."""
    units: Counter[int] = Counter()
    for item in cart.items.values():
        units[item.product_id] += item.quantity
    held = await db.execute(
        select(OrderItem.product_id, func.sum(OrderItem.quantity))
        .join(Order, Order.id == OrderItem.order_id)
        .where(
            Order.user_id == user_id,
            Order.status == OrderStatus.NEW,
            Order.payment_status.in_([s.value for s in UNPAID_PAYMENT_STATUSES]),
            OrderItem.product_id.in_(list(units)),
        )
        .group_by(OrderItem.product_id)
    )
    for product_id, quantity in held:
        units[product_id] += quantity
    limit = settings.MAX_UNPAID_UNITS_PER_PRODUCT
    for product_id, quantity in units.items():
        if quantity > limit:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"At most {limit} units of product {product_id} can be in unpaid "
                    "orders at once: order fewer, or pay for the earlier orders first"
                ),
            )


async def _shipping_address(db: AsyncSession, user_id: int, shipping_address_id: int) -> Address:
    """Look up an active shipping address for the user."""
    # Queried through this route's session, not read off
    # current_user.addresses: current_user is a detached snapshot from the
    # auth dependency (app/core/security.py) and cannot lazy-load a
    # relationship. Only an active address: deleting one only deactivates
    # it (kept for the orders already shipped there), and a deleted
    # address used to be accepted here like any other.
    address = (await db.execute(
        select(Address).where(
            Address.id == shipping_address_id,
            Address.user_id == user_id,
            Address.is_active,
        ).limit(1)
    )).scalars().first()
    if not address:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Shipping address not found"
        )
    return address


class _Sold(NamedTuple):
    products: dict[int, Product]
    variants: dict[int, ProductVariant]
    # The products that are sold by their variants only.
    by_variant_only: set[int]


async def _load_sold(db: AsyncSession, items: list[CartItem]) -> _Sold:
    """Everything the lines of an order read, in one query each and not one
    per line: the stock rows are locked meanwhile."""
    product_ids = {item.product_id for item in items}
    variant_ids = {item.variant_id for item in items if item.variant_id is not None}
    products = await db.scalars(select(Product).where(Product.id.in_(product_ids)))
    variants = await db.scalars(select(ProductVariant).where(ProductVariant.id.in_(variant_ids)))
    return _Sold(
        products={product.id: product for product in products},
        variants={variant.id: variant for variant in variants},
        by_variant_only=set(await db.scalars(with_active_variants(product_ids))),
    )


async def _add_order_line(db: AsyncSession, order: Order, item: CartItem, sold: _Sold) -> Decimal:
    """Process a single cart item, decrement stock, and add order item."""
    product = sold.products.get(item.product_id)
    # is_active is re-checked here, for product and variant alike, and
    # not only when the line is added: either can be withdrawn from
    # sale while it sits in a cart, and used to be ordered regardless.
    if not product or not product.is_active:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Product {item.product_id} not available in requested quantity"
        )

    variant = None
    if item.variant_id is not None:
        variant = sold.variants.get(item.variant_id)
        if not variant or variant.product_id != item.product_id or not variant.is_active:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Product {item.product_id} not available in requested quantity"
            )
    elif item.product_id in sold.by_variant_only:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Product {item.product_id} requires a variant"
        )

    price_at_time = cart_unit_price(product, variant)

    # Atomic conditional decrement instead of read-then-write: under
    # concurrent checkouts, two requests reading stock_quantity=1 and
    # both deciding "enough stock" would oversell. The WHERE clause
    # makes the check-and-decrement a single database operation, so
    # only one of two concurrent requests for the last unit can win.
    # A variant line decrements the variant's own stock_quantity, not
    # the parent Product's - the two are independent counters.
    if variant is not None:
        stock_update = await db.execute(
            update(ProductVariant).where(
                ProductVariant.id == variant.id,
                ProductVariant.stock_quantity >= item.quantity,
            ).values(
                stock_quantity=ProductVariant.stock_quantity - item.quantity
            ).execution_options(synchronize_session=False)
        )
    else:
        stock_update = await db.execute(
            update(Product).where(
                Product.id == item.product_id,
                Product.stock_quantity >= item.quantity,
            ).values(
                stock_quantity=Product.stock_quantity - item.quantity
            ).execution_options(synchronize_session=False)
        )
    if stock_update.rowcount == 0:  # type: ignore[attr-defined]  # execute() on UPDATE returns CursorResult at runtime
        await db.rollback()
        raise Problem(
            status.HTTP_409_CONFLICT,
            type=ProblemType.INSUFFICIENT_STOCK,
            detail=f"Product {item.product_id} not available in requested quantity",
        )

    order_item = OrderItem(
        order_id=order.id,
        product_id=product.id,
        variant_id=variant.id if variant else None,
        quantity=item.quantity,
        price_at_time=price_at_time,
        product_name_snapshot=product.name,
        variant_sku_snapshot=variant.sku if variant else None,
        variant_attributes_snapshot=variant.attributes if variant else None,
    )
    db.add(order_item)

    return price_at_time * item.quantity


async def _check_order_total(db: AsyncSession, order: Order, total_amount: Decimal) -> None:
    """Validate that order total is within allowed bounds and meets minimum charge."""
    if total_amount > ORDER_TOTAL_MAX:  # Order.total_amount is Numeric(10, 2)
        await db.rollback()
        raise Problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            type=ProblemType.VALIDATION_ERROR,
            detail="Order total exceeds the maximum amount",
        )
    # An order Stripe will not charge used to be placed anyway: it held its
    # stock until it expired, and every /pay was refused.
    minimum = MINIMUM_CHARGE.get(order.currency)
    if minimum is not None and total_amount < minimum:
        await db.rollback()
        raise Problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            type=ProblemType.VALIDATION_ERROR,
            detail=f"Order total is below the minimum charge of {minimum} {order.currency}",
        )
    # A currency without an entry in MINIMUM_CHARGE.
    if total_amount <= 0:
        await db.rollback()
        raise Problem(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            type=ProblemType.VALIDATION_ERROR,
            detail="Order total must be above zero",
        )
