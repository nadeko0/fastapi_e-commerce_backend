from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import (
    Annotated,
    Any,
    Literal,
)

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    WithJsonSchema,
    create_model,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from app.core.clock import UTCDatetime, utc_now
from app.core.config import settings
from app.core.text_input import first_unusable_text

# ITU-T E.164: "+", a country code whose first digit is 1-9, at most 15 digits
# in all (here also at least 5, as before). Applied to input schemas only.
E164_PHONE_PATTERN = r"^\+[1-9]\d{4,14}$"

# Text in a request body. The spaces around it go before the field's length
# limits are checked, so "     " is not a street. Input schemas only: a stored
# row must still be readable.
InputText = Annotated[str, StringConstraints(strip_whitespace=True)]

# What an INTEGER column holds (32-bit on PostgreSQL; SQLite takes 64-bit but
# refuses a Python int beyond that). An id, a quantity or a page number
# outside it cannot match or be stored, and reaching the driver it answered
# 500 ("integer out of range"); declared on the parameter or field it is a
# 422 like any other bad value.
INT32_MAX = 2_147_483_647
Int32 = Annotated[int, Field(ge=-INT32_MAX - 1, le=INT32_MAX)]
# For a field that sets its own lower bound (ge=0, ge=1): only the upper one.
# Two Field(ge=...) on one field do not combine reliably: the lower bound
# of the field went missing.
Int32Max = Annotated[int, Field(le=INT32_MAX)]

_ZERO = Decimal("0.00")


def store_currency() -> str:
    """The ISO 4217 code of the amounts a catalog, cart or statistics response
    carries (settings.STORE_CURRENCY), read when the response is built so a
    body without the field (a cache entry written before it existed) gets it."""
    return settings.STORE_CURRENCY


# A "currency" sibling of the amounts in a response (Zalando guideline 173).
StoreCurrency = Annotated[
    str,
    Field(
        default_factory=store_currency,
        pattern=r"^[A-Z]{3}$",
        description="ISO 4217 currency code of the amounts in this object.",
    ),
]
_CENT = Decimal("0.01")


class ResponseBody(BaseModel):
    """Base of a model a client reads, nested models included: in the OpenAPI
    document a field that has a default (an empty list, null, False) is
    listed as required, because a response always carries every field. Pydantic
    marks such a field optional by default, as it is for the request that
    builds the model, which made clients type `items?: ...` for a field that is
    always there. Only the serialization schema changes (Pydantic: config
    `json_schema_serialization_defaults_required`), so what a client may send
    is untouched. Not for a model that is also a request body: a model shared
    by input and output has its output side split off, as RequestBody says."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)


def published_values(values: Iterable[str]) -> Any:
    """A `Field` that lists the values a free-text response field takes in the
    OpenAPI document (`enum`) and checks nothing: a value outside the list
    (a provider adding a status) is still sent, never a 500. The same technique
    as the status filters of app/api/v1/admin/orders.py. Use as
    `status: Annotated[str, published_values(STATUSES)]`."""
    return Field(json_schema_extra={"enum": list(values)})


# What a money field of a response looks like on the wire: Pydantic writes a
# Decimal as a string, and every amount reaches a response quantized to cents
# (Numeric(10, 2) columns, _to_cents, whole-cent conversions of integer
# minor units). Schema only: nothing is validated against it.
MONEY_OUTPUT_SCHEMA = WithJsonSchema(
    {
        "type": "string",
        "pattern": r"^-?[0-9]+\.[0-9]{2}$",
        "examples": ["10.50"],
        "description": "Decimal string with exactly two fraction digits, in the currency of the object.",
    },
    mode="serialization",
)
ResponseMoney = Annotated[Decimal, MONEY_OUTPUT_SCHEMA]


class RequestBody(BaseModel):
    """Base of every model a client sends as a JSON request body, nested
    models included: a member the model does not declare is refused (a 422
    of type extra_forbidden naming the member) instead of silently dropped.
    A misspelled optional field (`phone_numer`) would otherwise be accepted
    and ignored, and the client would believe it had been applied (Pydantic
    ConfigDict `extra`, inherited by subclasses).

    Not for a model that is also read back as a response: a response model
    must keep reading rows and cache entries written under older shapes, so
    a model shared by input and output has its input side split off.
    Query parameter models stay on BaseModel: an unknown query parameter is
    ignored.

    Also the one place that refuses unusable text in a body: a string, a
    member name or a list element anywhere in it that holds a NUL character
    or a lone surrogate is a 422 at its loc (app/core/text_input.py says
    why). Run before the fields, on the raw input, so that it covers a field
    typed `Any` or a free-form dict as well as every `str`, and what a
    nested model sends is checked once more by that model, relative to
    itself (Pydantic: model_validator mode="before")."""

    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _refuse_unusable_text(cls, data: Any) -> Any:
        problem = first_unusable_text(data)
        if problem:
            raise ValidationError.from_exception_data(
                cls.__name__,
                [InitErrorDetails(
                    type=PydanticCustomError(problem["type"], problem["msg"]),
                    loc=problem["loc"],
                    input="",
                )],
            )
        return data


def input_schema(
    *,
    not_null: Iterable[str] = (),
    rules: Mapping[str, Mapping[str, Any]] | None = None,
    model: Mapping[str, Any] | None = None,
) -> Callable[[dict[str, Any], type[BaseModel]], None]:
    """A `json_schema_extra` for a request body: it says in the OpenAPI
    document what the code already enforces elsewhere (a validator, the
    route), without changing what is accepted or how a refusal reads. A rule
    moved into the field's own constraints (`min_length=1`, `gt=0`) would
    also change the error a client gets for it.

    - `not_null`: fields that may be omitted but not sent as null (their
      validator refuses it). Pydantic writes `T | None = None` as
      `anyOf [T, null]` with `default: null`; both go, leaving `T`.
    - `rules`: JSON Schema keywords added to a field's schema.
    - `model`: keywords added to the body's schema as a whole.

    A name that is not a property raises KeyError when the document is
    built, so a renamed field cannot leave a stale rule behind
    (Pydantic: Model config `json_schema_extra`, a callable)."""
    nullable = tuple(not_null)
    field_rules = {name: dict(keywords) for name, keywords in (rules or {}).items()}
    model_rules = dict(model or {})

    def extend(schema: dict[str, Any], _model: type[BaseModel]) -> None:
        properties = schema["properties"]
        for name in nullable:
            prop = properties[name]
            prop.pop("default", None)
            kept = [option for option in prop.pop("anyOf") if option != {"type": "null"}]
            if len(kept) == 1:
                prop.update(kept[0])
            else:
                prop["anyOf"] = kept
        for name, keywords in field_rules.items():
            properties[name].update(keywords)
        schema.update(model_rules)

    return extend


class Message(BaseModel):
    """The answer of a route that only confirms what it did."""
    message: str

class PaginationParams(BaseModel):
    """Common pagination parameters"""
    # offset = (page - 1) * size stays far inside a bigint
    page: Int32Max = Field(1, ge=1, description="Page number, from 1.")
    size: int = Field(20, ge=1, le=100, description="Items per page, 1 to 100.")
    sort_by: str | None = None
    sort_order: str | None = Field(None, pattern="^(asc|desc)$")

def sortable_pagination(name: str, fields: Sequence[str]) -> Any:
    """PaginationParams whose sort_by / sort_order document the fields one
    endpoint sorts by (see app.core.sorting). A value outside `fields` is
    ignored and the default order applies; it is not an error."""
    listed = ", ".join(fields)
    # The enum is published, not enforced: another value is ignored.
    # The description sits in the annotation, not in the default: a list
    # that reads this model through Depends() gets its parameters from
    # the annotations, and a description given on the default is lost.
    # Typed Any: mypy cannot read an Annotated alias as a field type here.
    definitions: dict[str, Any] = {
        "sort_by": (Annotated[Annotated[str, published_values(fields)] | None, Field(description=(
            f"Field to sort by: one of {listed}. Without it, or with any other "
            "value, the default order of the list applies (not an error)."))], None),
        "sort_order": (Annotated[str | None, Field(pattern="^(asc|desc)$", description=(
            "asc (the default) or desc; used with sort_by. Ties are broken by id "
            "in the same direction."))], None),
    }
    return create_model(name, __base__=PaginationParams, **definitions)

def cart_item_key(product_id: int, variant_id: int | None = None) -> str:
    """The Cart.items dict key for a given product/variant combination.

    A plain product (no variant) keeps the pre-existing "{product_id}" key
    unchanged, so carts written before variant support existed still parse
    and merge exactly as before. A variant line gets its own distinct key
    ("{product_id}:{variant_id}") so two different variants of the same
    product are separate cart lines, never merged with each other or with
    the plain-product line.
    """
    if variant_id is None:
        return str(product_id)
    return f"{product_id}:{variant_id}"

class CartItem(BaseModel):
    """Schema for cart items in Redis"""
    # Without this, gt=0 on quantity was only enforced on construction:
    # Cart.add_item/update_quantity assign to an existing line's quantity,
    # which stored 0 or a negative number unchecked. The cart then failed
    # this same constraint when read back from Redis and was treated as
    # empty, losing every line in it.
    model_config = ConfigDict(validate_assignment=True)

    product_id: int
    variant_id: int | None = None
    quantity: int = Field(..., gt=0)
    added_at: UTCDatetime = Field(default_factory=utc_now)
    # What the customer was shown when the line last went into the cart.
    # A record only: it lets a response say "the price has changed since",
    # and names a product that has since been deleted. Nothing displayed or
    # totalled is read from these three - that comes from the catalog at the
    # moment of the request (CartResponse.from_cart). Optional, because a
    # line is complete without them: product, variant, quantity.
    #
    # The names and the JSON shape are those of the cart format in use
    # before live pricing, where these were the displayed values and the
    # price was a float, so a cart already in Redis loads unchanged. A float
    # read from such a cart becomes the exact two-decimal Decimal it was
    # written from; this code writes the price as a decimal string.
    price_snapshot: Decimal | None = None
    name_snapshot: str | None = None
    image_snapshot: str | None = None

    @field_validator("price_snapshot")
    @classmethod
    def _two_decimal_places(cls, value: Decimal | None) -> Decimal | None:
        # Catalog prices are Numeric(10, 2). An old-format float such as
        # 14.5 arrives as Decimal("14.5"); this makes it print as 14.50.
        if value is None:
            return None
        try:
            return value.quantize(_CENT)
        except InvalidOperation:
            # More digits than a price can have (1E+40, say). Raised as
            # a validation error so a stored cart holding one is handled
            # like any other unreadable cart instead of as a 500.
            raise ValueError("not a valid price") from None


CART_LINE_PRODUCT_UNAVAILABLE = "product_unavailable"
CART_LINE_VARIANT_UNAVAILABLE = "variant_unavailable"
CART_LINE_INSUFFICIENT_STOCK = "insufficient_stock"


def cart_unit_price(product: Any, variant: Any | None) -> Decimal:
    """The current price of one unit of a cart line: the variant's
    price_override when it has one, otherwise the product's price. The same
    rule create_order (app/api/v1/orders/) charges by; `is not None`
    because an override of 0.00 is a price, not a missing one."""
    price: Decimal
    if variant is not None and variant.price_override is not None:
        price = variant.price_override
    else:
        price = product.price
    return price


def resolve_cart_line(
    item: CartItem,
    products: Mapping[int, Any],
    variants: Mapping[int, Any],
) -> tuple[Any | None, Any | None, str | None]:
    """Match a cart line against the catalog rows loaded for the cart.

    Returns (product, variant, unavailable_reason). The line can be bought
    when the reason is None; these are the conditions create_order checks
    before it takes stock. `product` is returned even when it is inactive,
    so that the line can still be shown under its current name.

    `products` and `variants` are keyed by id and hold anything with the
    attributes of the ORM rows (is_active, price, ...), which keeps this
    module free of the models and the function testable without a database.
    """
    product = products.get(item.product_id)
    if product is None or not product.is_active:
        return product, None, CART_LINE_PRODUCT_UNAVAILABLE
    if item.variant_id is None:
        return product, None, None
    variant = variants.get(item.variant_id)
    if variant is None or variant.product_id != item.product_id or not variant.is_active:
        return product, None, CART_LINE_VARIANT_UNAVAILABLE
    return product, variant, None


class CartResponseItem(ResponseBody):
    """One cart line as returned by the API, priced at the moment of the
    request."""
    product_id: int
    variant_id: int | None = None
    quantity: int
    added_at: datetime
    # Current name and main image of the product. For a product that no
    # longer exists, what was recorded when the line was added.
    name: str | None = None
    image: str | None = None
    # False when the product or variant is gone or withdrawn from sale. The
    # line is still listed, so the customer sees what happened to it, but
    # has no price and does not count towards the total.
    available: bool
    unavailable_reason: Literal["product_unavailable", "variant_unavailable"] | None = None
    # Current catalog price; None for an unavailable line.
    unit_price: ResponseMoney | None = None
    currency: StoreCurrency = Field(default_factory=store_currency)
    line_total: ResponseMoney | None = None
    # The price shown when the line was added, and whether the current one
    # differs from it. Information for the customer, never an error.
    price_when_added: ResponseMoney | None = None
    price_changed: bool = False


class CartResponse(ResponseBody):
    """A cart as returned by the API. Money is Decimal, serialized as a
    string ("19.98"), like the order total."""
    items: list[CartResponseItem] = Field(default_factory=list)
    # Sum of line_total over the available lines.
    total_amount: ResponseMoney = Field(default=_ZERO)
    currency: StoreCurrency = Field(default_factory=store_currency)
    # Number of lines, unavailable ones included.
    items_count: int = Field(default=0)
    last_modified: datetime

    @classmethod
    def from_cart(
        cls,
        cart: 'Cart',
        products: Mapping[int, Any],
        variants: Mapping[int, Any],
    ) -> 'CartResponse':
        """Price `cart` from the catalog rows loaded for it (see
        resolve_cart_line for what the two mappings hold). Nothing here
        reads a recorded price except to report that it has changed."""
        items = []
        total_amount = _ZERO
        for item in cart.items.values():
            product, variant, unavailable_reason = resolve_cart_line(item, products, variants)
            if product is not None:
                name = product.name
                image = product.images[0] if product.images else None
            else:
                name = item.name_snapshot
                image = item.image_snapshot or None

            unit_price = line_total = None
            price_changed = False
            if unavailable_reason is None:
                unit_price = cart_unit_price(product, variant)
                line_total = unit_price * item.quantity
                total_amount += line_total
                price_changed = (
                    item.price_snapshot is not None and item.price_snapshot != unit_price
                )

            items.append(CartResponseItem(
                product_id=item.product_id,
                variant_id=item.variant_id,
                quantity=item.quantity,
                added_at=item.added_at,
                name=name,
                image=image,
                available=unavailable_reason is None,
                unavailable_reason=unavailable_reason,
                unit_price=unit_price,
                line_total=line_total,
                price_when_added=item.price_snapshot,
                price_changed=price_changed,
            ))
        return cls(
            items=items,
            total_amount=total_amount,
            items_count=len(items),
            last_modified=cart.updated_at
        )


class CartValidationIssue(ResponseBody):
    """A reason the cart cannot be ordered as it stands."""
    product_id: int
    variant_id: int | None = None
    code: Literal["product_unavailable", "variant_unavailable", "insufficient_stock"]
    error: str
    # Set for insufficient_stock only.
    available: int | None = None
    requested: int | None = None


class CartPriceChange(ResponseBody):
    """A line whose price differs from the one it was added at."""
    product_id: int
    variant_id: int | None = None
    price_when_added: ResponseMoney
    current_price: ResponseMoney
    currency: StoreCurrency


class CartValidationResponse(ResponseBody):
    # True when the cart can be ordered right now: every line is available
    # and in stock. A changed price does not make it False.
    valid: bool
    issues: list[CartValidationIssue] = Field(default_factory=list)
    price_changes: list[CartPriceChange] = Field(default_factory=list)


class Cart(BaseModel):
    """Schema for shopping cart in Redis"""
    # The account the cart belongs to; None for a guest's cart. A guest cart
    # is identified by its Redis key alone (app/schemas/cart.py): the
    # identifier is a secret and is deliberately not repeated in the value.
    # An account cart is stored exactly as before, integer user_id included,
    # so carts already in Redis load and a worker still on the previous code
    # reads what this code writes for an account.
    user_id: int | None = None
    items: dict[str, CartItem] = Field(default_factory=dict)  # cart_item_key(product_id, variant_id) -> CartItem
    created_at: UTCDatetime = Field(default_factory=utc_now)
    updated_at: UTCDatetime = Field(default_factory=utc_now)
    # When Redis will drop the cart unless it is written again: re-stamped
    # by RedisService on every write, together with the key's TTL.
    expires_at: UTCDatetime

    def add_item(
        self,
        product_id: int,
        quantity: int,
        price: Decimal | None = None,
        name: str | None = None,
        image: str | None = None,
        variant_id: int | None = None,
    ) -> None:
        """Add or update item in cart. A given product_id+variant_id pair
        merges quantities; a different variant_id (or no variant_id) for
        the same product_id is a distinct line.

        `price`, `name` and `image` are what the customer is being shown as
        they add the item. Adding more of an existing line records them
        again: the customer has just seen the current price, so that is the
        one a later change is measured against. added_at stays that of the
        first add."""
        str_id = cart_item_key(product_id, variant_id)
        if str_id in self.items:
            line = self.items[str_id]
            # Quantity first: it is the assignment that can be refused (a
            # result of zero or less), and the line must then be untouched.
            line.quantity += quantity
            line.price_snapshot = price
            line.name_snapshot = name
            line.image_snapshot = image
        else:
            self.items[str_id] = CartItem(
                product_id=product_id,
                variant_id=variant_id,
                quantity=quantity,
                price_snapshot=price,
                name_snapshot=name,
                image_snapshot=image
            )
        self.updated_at = utc_now()

    def remove_item(self, product_id: int, variant_id: int | None = None) -> None:
        """Remove item from cart"""
        str_id = cart_item_key(product_id, variant_id)
        if str_id in self.items:
            del self.items[str_id]
            self.updated_at = utc_now()

    def update_quantity(self, product_id: int, quantity: int, variant_id: int | None = None) -> None:
        """Update item quantity"""
        str_id = cart_item_key(product_id, variant_id)
        if str_id in self.items:
            self.items[str_id].quantity = quantity
            self.updated_at = utc_now()

    def clear(self) -> None:
        """Clear all items from cart"""
        self.items.clear()
        self.updated_at = utc_now()

    def merge(self, other: 'Cart', max_lines: int) -> int:
        """Take the lines of `other` into this cart (a guest's cart into the
        account's, at login). `other` is not changed.

        A line present in both: the quantities are added up, as if the
        customer had added the guest quantity to the account cart, capped at
        the int32 maximum the quantity column and schemas allow. Like an
        add, it re-records the price, name and image - those of the guest
        line, the one the customer has just been looking at - and keeps the
        earlier added_at. Stock is not looked at: this must never be a
        reason to refuse, and a quantity above stock is reported by
        /cart/validate and refused at checkout like any other.

        A line only in `other` is taken as it is, in `other`'s order, while
        this cart has fewer than `max_lines` lines. Returns how many lines
        of `other` did not fit."""
        left_out = 0
        for theirs in other.items.values():
            str_id = cart_item_key(theirs.product_id, theirs.variant_id)
            mine = self.items.get(str_id)
            if mine is not None:
                mine.quantity = min(mine.quantity + theirs.quantity, INT32_MAX)
                mine.price_snapshot = theirs.price_snapshot
                mine.name_snapshot = theirs.name_snapshot
                mine.image_snapshot = theirs.image_snapshot
                mine.added_at = min(mine.added_at, theirs.added_at)
            elif len(self.items) < max_lines:
                self.items[str_id] = theirs.model_copy()
            else:
                left_out += 1
        self.updated_at = utc_now()
        return left_out

    @property
    def total_items(self) -> int:
        """Get total number of items in cart"""
        return sum(item.quantity for item in self.items.values())

    # There is deliberately no total_amount here. A total computed from the
    # stored lines would be a total at recorded prices, which is what the
    # customer was shown before being charged something else; the only
    # total is CartResponse.from_cart's, priced from the catalog.
