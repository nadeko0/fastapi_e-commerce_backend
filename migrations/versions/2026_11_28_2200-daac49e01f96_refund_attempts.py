"""refund attempts

A refund request is recorded before the provider call, so a retry with the
same Idempotency-Key reuses the amount sent first and is refused once
Stripe's idempotency key may have expired (at least 24 hours).

Additive only: a new table, nothing existing changes, so the previous
release runs unchanged on this schema (rolling deploy).

Revision ID: daac49e01f96
Revises: 0c86df1cbf98
Create Date: 2026-11-28 22:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'daac49e01f96'
down_revision: Union[str, None] = '0c86df1cbf98'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'refund_attempts',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('payment_id', sa.Integer(), nullable=False),
        sa.Column('idempotency_key', sa.String(length=255), nullable=False),
        sa.Column('amount', sa.Integer(), nullable=True),
        sa.Column('refund_id', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint('amount IS NULL OR amount > 0', name='ck_refund_attempt_amount_positive'),
        sa.ForeignKeyConstraint(['payment_id'], ['payments.id'], name='fk_refund_attempts_payment_id_payments'),
        sa.PrimaryKeyConstraint('id', name='refund_attempts_pkey'),
        sa.UniqueConstraint('payment_id', 'idempotency_key', name='uix_refund_attempt_payment_key'),
    )


def downgrade() -> None:
    op.drop_table('refund_attempts')
