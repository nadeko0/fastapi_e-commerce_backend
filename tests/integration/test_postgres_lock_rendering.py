"""The row locks the address, erasure and stock paths take, as PostgreSQL
would receive them.

SQLite ignores FOR UPDATE, so what a lock really blocks can only be shown on
a real server (tests/integration/test_postgres_only.py holds a row with a
second connection for that). These tests pin the statements the code sends:
which rows are locked, in which order, and with which lock strength. They run
on SQLite because only the PostgreSQL rendering is inspected, not executed.
"""
import pytest
from payment_support import Shop
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

USERS = "/api/v1/users"
LEGAL = "/api/v1/legal"


@pytest.fixture
def postgres_sql():
    """Every ORM statement any session executes while the fixture is active,
    as Postgres would receive it."""
    rendered = []

    def _record(state):
        rendered.append(str(state.statement.compile(dialect=postgresql.dialect())))

    event.listen(Session, "do_orm_execute", _record)
    yield rendered
    event.remove(Session, "do_orm_execute", _record)


def _locks(rendered, table):
    return [s for s in rendered
            if f"FROM {table}" in s and ("FOR NO KEY UPDATE" in s or "FOR UPDATE" in s)]


def test_an_address_change_locks_the_user_row_for_no_key_update(client, db_session, postgres_sql):
    shop = Shop(client, db_session)
    buyer = shop.buyer()

    postgres_sql.clear()
    response = client.post(f"{USERS}/addresses", headers=buyer.headers, json={
        "street": "2 Side St", "city": "Town", "state": "ST",
        "postal_code": "10002", "country": "US",
    })

    assert response.status_code == 201, response.text
    # FOR NO KEY UPDATE, not FOR UPDATE: an address's foreign key check on
    # the user takes FOR KEY SHARE, which FOR UPDATE would block (40P01).
    user_locks = _locks(postgres_sql, "users")
    assert user_locks, "the address change never locked the user row"
    assert all("FOR NO KEY UPDATE" in s for s in user_locks), user_locks


def test_erasure_locks_the_user_then_its_new_orders_in_id_order(
    client, db_session, monkeypatch, postgres_sql
):
    for name in ("send_gdpr_request_received", "send_gdpr_deletion_confirmation"):
        monkeypatch.setattr(f"app.services.email.{name}", lambda *a, **k: True)
    shop = Shop(client, db_session)
    buyer = shop.buyer()
    shop.order_of(buyer, shop.product(stock=10), quantity=2)

    postgres_sql.clear()
    response = client.post(f"{LEGAL}/data-request", headers=buyer.headers, json={
        "request_type": "deletion", "password": "Str0ngPass1",
    })

    assert response.status_code == 200, response.text
    # The user's row with FOR NO KEY UPDATE (see the address test), before the
    # stock rows of the restock: the reverse order deadlocked against a
    # checkout placing an order for the same user.
    user_locks = _locks(postgres_sql, "users")
    assert user_locks, "erasure never locked the user row"
    assert all("FOR NO KEY UPDATE" in s for s in user_locks), user_locks
    # Only the account's NEW orders, locked in id order so the expiry sweep or
    # an admin cancel cannot take them in the other order (40P01).
    order_locks = _locks(postgres_sql, "orders")
    assert order_locks, "erasure never locked the order rows"
    statement = order_locks[0]
    assert "WHERE orders.user_id" in statement, statement
    assert "AND orders.status" in statement, statement
    assert "ORDER BY orders.id" in statement, statement


def test_checkout_locks_the_variant_rows_in_id_order(client, db_session, postgres_sql):
    shop = Shop(client, db_session)
    product = shop.product(stock=10)
    variant = shop.variant(product, stock=10)
    buyer = shop.buyer()
    assert shop.add_to_cart(buyer, product, variant=variant).status_code == 200

    postgres_sql.clear()
    response = shop.place_order(buyer)

    assert response.status_code == 201, response.text
    variant_locks = list(_locks(postgres_sql, "product_variants"))
    assert variant_locks, "checkout never locked the variant row"
    statement = variant_locks[0]
    # The requested variants only, in id order: WHERE NULL would lock every
    # variant, and without ORDER BY two checkouts of the same rows can deadlock.
    assert "product_variants.id IN" in statement, statement
    assert "ORDER BY product_variants.id" in statement, statement
