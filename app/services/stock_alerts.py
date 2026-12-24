"""What the low stock alert (app/tasks.py, check_low_stock) lists."""

from typing import NamedTuple

from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.models.product import Product, ProductVariant


class LowStock(NamedTuple):
    id: int  # the product's
    name: str  # with the SKU when the row is a variant
    stock_quantity: int


def low_stock(db: Session, threshold: int) -> list[LowStock]:
    """Everything that can be bought and has `threshold` units or fewer left.
    Same rule as app/services/orders.py: a product with an active variant is
    bought through its variants, so their stock counts and its own does not."""
    products = db.execute(
        select(Product.id, Product.name, Product.stock_quantity).where(
            Product.is_active,
            Product.stock_quantity <= threshold,
            ~exists().where(ProductVariant.product_id == Product.id, ProductVariant.is_active),
        )
    )
    variants = db.execute(
        select(Product.id, Product.name, ProductVariant.sku, ProductVariant.stock_quantity)
        .join(ProductVariant, ProductVariant.product_id == Product.id)
        .where(Product.is_active, ProductVariant.is_active, ProductVariant.stock_quantity <= threshold)
    )
    rows = [LowStock(r.id, r.name, r.stock_quantity) for r in products]
    rows += [LowStock(r.id, f"{r.name} ({r.sku})", r.stock_quantity) for r in variants]
    return sorted(rows)
