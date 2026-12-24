"""orders.cart_updated_at

Which state of the cart an order was built from (the cart's own updated_at,
which every change to it moves). The cart is emptied in Redis only after the
order is committed, so a second request could read it once more and place the
same order again; it now finds the order made from that cart.

Additive only: a nullable column without a default (a catalog-only change on
PostgreSQL), NULL for every existing order, so the previous release runs
unchanged on this schema.

Revision ID: c41e8a6f20d7
Revises: 5b0d7e3c91aa
Create Date: 2026-12-24 11:00:00.000000+00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'c41e8a6f20d7'
down_revision: Union[str, None] = '5b0d7e3c91aa'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_context().dialect.name == 'postgresql':
        # The table is locked only for an instant, but a wait for that lock
        # makes every later query on it wait too: give up and be run again.
        op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column('orders', sa.Column('cart_updated_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('orders', 'cart_updated_at')
