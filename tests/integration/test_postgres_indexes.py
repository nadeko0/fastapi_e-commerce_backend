"""Index behaviour that only a real PostgreSQL server shows (skipped on SQLite).

A btree entry has to fit in about a third of a page, and a long description
is part of the (name, description) key of the old idx_product_name_description.

The plans are those of the statements the routes really send: an index whose
expression, order or condition does not match them is not used.
"""
import random
import string

import pytest
from conftest import async_engine, requires_postgres
from sqlalchemy import event, text
from test_admin_orders import _admin_headers, _customer, _headers, _order, _product

from app.models.category import Category
from app.models.product import Product

API = "/api/v1"

pytestmark = requires_postgres


def _incompressible(length):
    # Random letters: TOAST compression cannot shrink them below the limit.
    rng = random.Random(7)
    return "".join(rng.choices(string.ascii_letters + string.digits, k=length))


def test_a_product_with_a_very_long_description_can_be_stored(db_session):
    category = Category(name="Books", level=0, path=[])
    db_session.add(category)
    db_session.flush()
    product = Product(
        name="Long read",
        description=_incompressible(10_000),
        price=10,
        stock_quantity=1,
        category_id=category.id,
    )
    db_session.add(product)
    db_session.commit()

    assert db_session.get(Product, product.id) is not None


@pytest.fixture
def plans(client, db_session):
    """plans(marker, path, without=..., **request): the plans of the statements
    containing `marker` that a GET sends, with the plan steps in `without`
    switched off. Planned in the transaction of db_session, so rows a test
    added there count without being committed."""
    def _plans(marker, path, *, without=(), **request):
        sent = []

        def record(conn, cursor, statement, parameters, context, executemany):
            sent.append((statement, parameters))

        event.listen(async_engine.sync_engine, "before_cursor_execute", record)
        try:
            response = client.get(f"{API}{path}", **request)
        finally:
            event.remove(async_engine.sync_engine, "before_cursor_execute", record)
        assert response.status_code == 200, response.text

        connection = db_session.connection()
        for step in without:
            connection.execute(text(f"SET LOCAL enable_{step} = off"))
        found = [
            "\n".join(row[0] for row in connection.exec_driver_sql(f"EXPLAIN {statement}", parameters))
            for statement, parameters in sent if marker in statement
        ]
        db_session.rollback()
        assert found, f"no statement with {marker!r}"
        return found
    return _plans


def test_the_newest_orders_and_products_are_read_from_an_index(client, db_session, plans):
    _order(db_session, _customer(db_session, "mine@example.com"))
    product = _product(db_session)
    product.images = ["https://example.com/widget.png"]
    db_session.commit()

    # The tables hold a row or two: reading them whole and sorting is cheaper
    # than any index.
    small = ("seqscan", "sort")
    (admin_list,) = plans("ORDER BY orders.created_at DESC", "/admin/orders", without=small,
                          headers=_admin_headers(client, db_session))
    (own_list,) = plans("ORDER BY orders.created_at DESC", "/users/orders", without=small,
                        headers=_headers(client, "mine@example.com"))
    (catalog,) = plans("ORDER BY products.created_at DESC", "/products", without=small,
                       params={"sort_by": "created_at_desc"})

    assert "Index Scan Backward using idx_order_created_at" in admin_list
    assert "Index Scan Backward using idx_order_user_created_at" in own_list
    assert "Index Scan Backward using idx_product_active_created_at" in catalog


@pytest.mark.parametrize(("path", "name"), [("/products/search", "query"), ("/products", "search_query")])
def test_the_text_search_uses_the_trigram_indexes(db_session, plans, path, name):
    category = Category(name="Shelf", level=0, path=[])
    db_session.add(category)
    db_session.flush()
    db_session.execute(text(
        "INSERT INTO products (name, description, price, stock_quantity, images, characteristics,"
        " category_id, is_active, created_at, updated_at)"
        " SELECT md5(n::text), md5(n::text), 1, 1, '{}', '{}', :category, true, now(), now()"
        " FROM generate_series(1, 5000) n"
    ), {"category": category.id})
    db_session.execute(text("ANALYZE products"))
    # As autovacuum does: new entries wait in a list that every search reads whole.
    for column in ("name", "description"):
        db_session.execute(text(f"SELECT gin_clean_pending_list('idx_product_{column}_trgm')"))

    found = plans("ILIKE", path, params={name: "widget"})

    assert len(found) == 2  # the count and the page
    for plan in found:
        assert "idx_product_name_trgm" in plan
        assert "idx_product_description_trgm" in plan
