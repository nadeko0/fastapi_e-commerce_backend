"""payments.retried_at

When a payment attempt was last sent to the provider again. While it is being
sent, no other attempt of the order may start; the check used the attempt's
creation time, so the retry of an attempt older than
PAYMENT_ATTEMPT_STALE_AFTER_MINUTES blocked nobody.

Additive only: a nullable column without a default (a catalog-only change on
PostgreSQL), NULL for every existing row (never retried, as far as this column
knows), so the previous release runs unchanged on this schema.

Revision ID: 5b0d7e3c91aa
Revises: 6c31d9b20dc1
Create Date: 2026-12-24 10:00:00.000000+00:00

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '5b0d7e3c91aa'
down_revision: Union[str, None] = '6c31d9b20dc1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_context().dialect.name == 'postgresql':
        # The table is locked only for an instant, but a wait for that lock
        # makes every later query on it wait too: give up and be run again.
        op.execute("SET LOCAL lock_timeout = '10s'")
    op.add_column('payments', sa.Column('retried_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('payments', 'retried_at')
