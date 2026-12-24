"""clear the client_secret of paid payment attempts

A PaymentIntent's client_secret lets a browser finish the payment, and Stripe
asks not to store it (https://docs.stripe.com/api/payment_intents/object). The
application now drops it when the attempt is paid; this does the same for the
attempts paid before. One of a failed attempt stays: it marks a PaymentIntent
that still has to be cancelled (open_payment_attempts in
app/services/orders.py), and goes with it.

Data only: the previous release reads the column as nullable already, and
answers a repeated /pay of a paid attempt with null. On PostgreSQL it runs in
steps of 5000 ids, each committed, so no payment waits for the whole table.
There is nothing to bring back on a downgrade.

Revision ID: 7d51a9c3e2f8
Revises: 4b8e2f60c917
Create Date: 2026-12-24 14:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = '7d51a9c3e2f8'
down_revision: Union[str, None] = '4b8e2f60c917'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CLEAR = "UPDATE payments SET client_secret = NULL WHERE status = 'succeeded' AND client_secret IS NOT NULL"


def upgrade() -> None:
    context = op.get_context()
    if context.dialect.name != 'postgresql':
        op.execute(CLEAR)
        return
    with context.autocommit_block():
        op.execute(f"""
DO $$
DECLARE
    done bigint := 0;
    last bigint := (SELECT coalesce(max(id), 0) FROM payments);
BEGIN
    WHILE done < last LOOP
        {CLEAR}
            AND id > done AND id <= done + 5000;
        COMMIT;
        done := done + 5000;
    END LOOP;
END $$
""")


def downgrade() -> None:
    pass
