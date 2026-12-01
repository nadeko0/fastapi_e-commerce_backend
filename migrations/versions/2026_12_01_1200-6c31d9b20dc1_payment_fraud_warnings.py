"""payment fraud warnings

Stripe Radar early fraud warnings (radar.early_fraud_warning.created and
.updated) are recorded per payment for an admin to act on. Nothing else
changes: the payment, the order and refunds are not touched.

Additive only: a new table, nothing existing changes, so the previous
release runs unchanged on this schema (rolling deploy).

Revision ID: 6c31d9b20dc1
Revises: daac49e01f96
Create Date: 2026-12-01 12:00:00.000000+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6c31d9b20dc1'
down_revision: Union[str, None] = 'daac49e01f96'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'payment_fraud_warnings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('payment_id', sa.Integer(), nullable=False),
        sa.Column('warning_id', sa.String(), nullable=False),
        sa.Column('fraud_type', sa.String(), nullable=True),
        sa.Column('actionable', sa.Boolean(), nullable=True),
        sa.Column('reported_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ['payment_id'], ['payments.id'], name='fk_payment_fraud_warnings_payment_id_payments'
        ),
        sa.PrimaryKeyConstraint('id', name='payment_fraud_warnings_pkey'),
        sa.UniqueConstraint('warning_id', name='uix_payment_fraud_warning_id'),
    )
    op.create_index(
        'idx_payment_fraud_warning_payment_id', 'payment_fraud_warnings', ['payment_id'], unique=False
    )


def downgrade() -> None:
    op.drop_index('idx_payment_fraud_warning_payment_id', table_name='payment_fraud_warnings')
    op.drop_table('payment_fraud_warnings')
