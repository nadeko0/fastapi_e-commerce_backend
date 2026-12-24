"""orders.ship_to_name and orders.ship_to_phone

Whom an order is for. Checkout requires the customer's name and phone, but the
order kept only the address (d7a3b9e15c28), so nobody could tell from an order
whom to deliver it to, and after an erasure of the account the name was gone
while the paid order still had to be sent.

The columns are nullable without a default (a catalog-only change on
PostgreSQL). Existing orders get the name and phone the account has now, the
only ones there are; the orders of an erased account have none and stay NULL.
On PostgreSQL that is done in steps of 5000 ids, each committed, so that a
checkout or a payment does not wait for the whole table. A migration stopped
half way is simply run again.

Additive only: the previous release runs unchanged on this schema. The orders
it places after this migration have NULL here.

Revision ID: 4b8e2f60c917
Revises: 9f27c1d84b60
Create Date: 2026-12-24 13:00:00.000000+00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '4b8e2f60c917'
down_revision: Union[str, None] = '9f27c1d84b60'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = ('ship_to_name', 'ship_to_phone')

BACKFILL = """
UPDATE orders SET ship_to_name = users.full_name, ship_to_phone = users.phone
FROM users
WHERE users.id = orders.user_id AND users.email NOT LIKE '%@deleted.invalid'
"""


def upgrade() -> None:
    context = op.get_context()
    if context.dialect.name != 'postgresql':
        for column in COLUMNS:
            op.add_column('orders', sa.Column(column, sa.String(), nullable=True))
        op.execute(BACKFILL)
        return

    # The table is locked only for an instant, but a wait for that lock
    # makes every later query on it wait too: give up and be run again.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for column in COLUMNS:
        op.add_column('orders', sa.Column(column, sa.String(), nullable=True), if_not_exists=True)
    with context.autocommit_block():
        op.execute(f"""
DO $$
DECLARE
    done bigint := 0;
    last bigint := (SELECT coalesce(max(id), 0) FROM orders);
BEGIN
    WHILE done < last LOOP
        {BACKFILL.strip()}
            AND orders.id > done AND orders.id <= done + 5000;
        COMMIT;
        done := done + 5000;
    END LOOP;
END $$
""")


def downgrade() -> None:
    for column in reversed(COLUMNS):
        op.drop_column('orders', column)
