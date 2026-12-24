"""indexes for the newest-first lists and the text search, unused ones dropped

Added:
- idx_order_created_at, idx_order_user_created_at, idx_product_active_created_at:
  the order of the admin's order list, of a customer's own and of the catalog
  sorted by date, so that a page stops reading after its rows. The second
  replaces idx_order_user_id, which it begins with.
- idx_product_name_trgm, idx_product_description_trgm: the search is
  ILIKE '%x%', which only a trigram index serves
  (https://www.postgresql.org/docs/18/pgtrgm.html). The extension pg_trgm comes
  with the server and is a trusted one: creating it takes the CREATE privilege
  on the database, not a superuser. PostgreSQL only.

Dropped, because no query can use them or another index begins with the same
columns:
- users: is_email_verified is never filtered on; the other two begin with a
  column that is not. idx_user_activity holds last_login, so every login wrote
  to every index of the table (no heap-only update,
  https://www.postgresql.org/docs/18/storage-hot.html).
- categories: path and level are never filtered on.
- addresses: idx_address_user and the partial uix_user_default_address serve
  what idx_address_default did; nearly every address is active.
- payments and payment_discrepancies: the unique constraints
  uix_payment_order_idempotency_key and uix_payment_discrepancy begin with the
  same column.

Built and dropped CONCURRENTLY on PostgreSQL, as in 821e97899aca: writes to the
tables go on. A build that failed leaves an invalid index, which IF NOT EXISTS
would take for the finished one, so each index is dropped before it is built:
after a failure the migration is simply run again. The new indexes come first,
so no query is without one meanwhile. Only indexes change: the previous
release runs unchanged on this schema.

The downgrade leaves the extension in place.

Revision ID: 9f27c1d84b60
Revises: c41e8a6f20d7
Create Date: 2026-12-24 12:00:00.000000+00:00

"""
import contextlib
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = '9f27c1d84b60'
down_revision: Union[str, None] = 'c41e8a6f20d7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (name, table, columns, condition)
ADDED = [
    ('idx_order_created_at', 'orders', ['created_at', 'id'], None),
    ('idx_order_user_created_at', 'orders', ['user_id', 'created_at', 'id'], None),
    ('idx_product_active_created_at', 'products', ['created_at', 'id'], 'is_active'),
]
# name -> column of products
TRIGRAM = {
    'idx_product_name_trgm': 'name',
    'idx_product_description_trgm': 'description',
}
DROPPED = [
    ('idx_order_user_id', 'orders', ['user_id'], None),
    ('idx_user_email_verified', 'users', ['is_email_verified'], None),
    ('idx_user_gdpr', 'users', ['gdpr_consent', 'privacy_policy_accepted', 'data_deletion_requested'], None),
    ('idx_user_activity', 'users', ['last_login', 'last_activity_date', 'is_active'], None),
    ('idx_category_path', 'categories', ['path'], None),
    ('idx_category_level', 'categories', ['level'], None),
    ('idx_address_default', 'addresses', ['user_id', 'is_default'], None),
    ('idx_address_active', 'addresses', ['is_active'], None),
    ('idx_payment_order_id', 'payments', ['order_id'], None),
    ('idx_payment_discrepancy_payment_id', 'payment_discrepancies', ['payment_id'], None),
]


def _on_postgres() -> bool:
    return op.get_context().dialect.name == 'postgresql'


def _autocommit():
    return op.get_context().autocommit_block() if _on_postgres() else contextlib.nullcontext()


def _drop(name: str, table: str) -> None:
    op.drop_index(name, table_name=table, if_exists=True, postgresql_concurrently=_on_postgres())


def _build(name: str, table: str, columns: list, where: Union[str, None] = None, **options) -> None:
    _drop(name, table)
    condition = None if where is None else sa.text(where)
    op.create_index(
        name, table, columns, postgresql_concurrently=_on_postgres(),
        postgresql_where=condition, sqlite_where=condition, **options,
    )


def upgrade() -> None:
    with _autocommit():
        for index in ADDED:
            _build(*index)
        if _on_postgres():
            op.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
            for name, column in TRIGRAM.items():
                _build(name, 'products', [column], postgresql_using='gin',
                       postgresql_ops={column: 'gin_trgm_ops'})
        for name, table, _columns, _where in DROPPED:
            _drop(name, table)


def downgrade() -> None:
    with _autocommit():
        for index in DROPPED:
            _build(*index)
        for name in TRIGRAM if _on_postgres() else ():
            _drop(name, 'products')
        for name, table, _columns, _where in ADDED:
            _drop(name, table)
