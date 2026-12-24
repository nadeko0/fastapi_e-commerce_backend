"""
Two requests that want the same row, on a real PostgreSQL server: a wait for a
stuck transaction ends in seconds with an answer that can be retried, and an
admin's change of a variant takes its locks in the order a checkout does.

Skipped unless TEST_DATABASE_URL names a server; CI's integration job runs it.
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import TestingSessionLocal, async_engine, requires_postgres
from fastapi.testclient import TestClient
from payment_support import Shop, new_key, reset_provider
from sqlalchemy import event, text

from app.core.config import settings
from app.main import app

pytestmark = requires_postgres

API = settings.API_V1_STR


@pytest.fixture
def shop(client, db_session, monkeypatch):
    monkeypatch.setattr(
        "app.api.v1.orders.create.send_order_received_email", lambda *a, **k: True)
    reset_provider()
    yield Shop(client, db_session)
    reset_provider()


def test_a_request_behind_a_stuck_transaction_is_told_to_retry(shop):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    shop.db.rollback()
    with TestingSessionLocal() as holder:
        # Its own idle timeout is off: the waiting side is what is tested.
        holder.execute(text("SET LOCAL idle_in_transaction_session_timeout = 0"))
        holder.execute(text("SELECT id FROM orders FOR UPDATE"))
        started = time.monotonic()
        answer = shop.pay(buyer, order["id"], amount=order["total_amount"])
        waited = time.monotonic() - started
        holder.rollback()

    assert answer.status_code == 503, answer.text
    assert answer.headers["Retry-After"] == "5"
    assert answer.json()["detail"] == "The data is being changed by another request, please retry"
    assert waited < 20
    assert shop.pay(buyer, order["id"], amount=order["total_amount"]).status_code == 200


def test_a_variant_change_and_a_checkout_do_not_deadlock(shop):
    product = shop.product(stock=5)
    buyer, admin = shop.buyer(), shop.admin()
    # A cart from before the product had variants: a plain line and a variant's,
    # so the checkout locks both rows.
    assert shop.add_to_cart(buyer, product).status_code == 200
    variant = shop.variant(product, stock=5)
    assert shop.add_to_cart(buyer, product, variant=variant).status_code == 200
    url = f"{API}/admin/products/{product.id}/variants/{variant.id}"
    etag = shop.client.get(url, headers=admin).headers["etag"]
    checkout_has_product, admin_has_variant = threading.Event(), threading.Event()

    def meet(conn, cursor, statement, *rest):
        statement = statement.lower()
        if "for no key update" not in statement:
            return
        if statement.startswith("select products.id \n"):  # lock_stock_rows
            checkout_has_product.set()
            admin_has_variant.wait(3)
        elif "from product_variants" in statement and not admin_has_variant.is_set():
            admin_has_variant.set()

    def place():
        with TestClient(app) as own:
            return own.post(f"{API}/orders", json={"shipping_address_id": buyer.address_id},
                            headers={**buyer.headers, "Idempotency-Key": new_key()})

    def change():
        with TestClient(app) as own:
            return own.put(url, json={"stock_quantity": 7}, headers={**admin, "If-Match": etag})

    event.listen(async_engine.sync_engine, "after_cursor_execute", meet)
    try:
        with ThreadPoolExecutor(2) as pool:
            placing = pool.submit(place)
            assert checkout_has_product.wait(15)
            changing = pool.submit(change)
            placed, changed = placing.result(), changing.result()
    finally:
        event.remove(async_engine.sync_engine, "after_cursor_execute", meet)

    # The checkout is refused for its plain line (the product is sold by variant
    # now), after it has locked both rows; the change then goes through.
    assert placed.status_code == 409, placed.text
    assert "variant" in placed.json()["detail"]
    assert changed.status_code == 200, changed.text
    assert shop.stock(variant) == 7
