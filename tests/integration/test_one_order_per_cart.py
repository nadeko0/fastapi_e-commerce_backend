"""
One state of a cart makes one order.

The cart is emptied in Redis after the order is committed, so a second
request (a double click with two keys, a second tab) that reads it in between
still sees every line. It used to place the same order again.
"""
import pytest
from conftest import async_engine
from fastapi.concurrency import run_in_threadpool
from payment_support import Shop, new_key, order_state
from sqlalchemy import event

from app.core.config import settings
from app.models.order import Order
from app.models.user import User
from app.services.redis_async import AsyncRedisService


@pytest.fixture
def shop(client, db_session, monkeypatch):
    for name in (
        "app.api.v1.orders.create.send_order_received_email",
        "app.api.v1.orders.manage.send_order_cancellation_email",
    ):
        monkeypatch.setattr(name, lambda *a, **k: True)
    return Shop(client, db_session)


def _before_the_cart_is_emptied(monkeypatch, request):
    """Run `request` once in the window between an order's commit and the
    emptying of its cart; returns the list its response will be in."""
    real = AsyncRedisService.remove_ordered_items_atomic
    responses = []

    async def _meanwhile(self, user_id, ordered):
        if not responses:
            responses.append(None)  # the request may get here itself
            responses[0] = await run_in_threadpool(request)
        return await real(self, user_id, ordered)

    monkeypatch.setattr(AsyncRedisService, "remove_ordered_items_atomic", _meanwhile)
    return responses


def test_a_second_request_for_the_same_cart_is_refused(shop, monkeypatch):
    product, buyer = shop.product(stock=5), shop.buyer()
    assert shop.add_to_cart(buyer, product).status_code == 200
    second = _before_the_cart_is_emptied(monkeypatch, lambda: shop.place_order(buyer))

    assert shop.place_order(buyer).status_code == 201

    assert second[0].status_code == 409, second[0].text
    assert "already been ordered" in second[0].json()["detail"]
    assert shop.db.query(Order).count() == 1
    assert shop.stock(product) == 4


def test_the_same_key_gets_its_order_while_the_cart_is_still_full(shop, monkeypatch):
    # The retry looked its key up before the first request committed.
    from app.api.v1.orders import create

    product, buyer, key = shop.product(stock=5), shop.buyer(), new_key()
    assert shop.add_to_cart(buyer, product).status_code == 200
    real_lookup = create._order_by_idempotency_key
    lookups = []

    async def _too_early(db, user_id, idempotency_key):
        lookups.append(None)
        if len(lookups) == 2:  # the retry's first look
            return None
        return await real_lookup(db, user_id, idempotency_key)

    monkeypatch.setattr(create, "_order_by_idempotency_key", _too_early)
    retry = _before_the_cart_is_emptied(monkeypatch, lambda: shop.place_order(buyer, key=key))

    first = shop.place_order(buyer, key=key)

    assert (first.status_code, retry[0].status_code) == (201, 201), retry[0].text
    assert retry[0].json()["id"] == first.json()["id"]
    assert shop.db.query(Order).count() == 1


def test_a_cart_that_could_not_be_emptied_is_not_ordered_again_until_it_changes(
    shop, monkeypatch
):
    product, buyer = shop.product(stock=5), shop.buyer()
    assert shop.add_to_cart(buyer, product).status_code == 200

    async def _redis_is_down(self, user_id, ordered):
        return False

    with monkeypatch.context() as patched:
        patched.setattr(AsyncRedisService, "remove_ordered_items_atomic", _redis_is_down)
        order = shop.place_order(buyer).json()
    assert shop.place_order(buyer).status_code == 409

    # Cancelled, the same cart can be ordered after all; so can a changed one.
    assert shop.cancel(buyer, order["id"]).status_code == 200
    again = shop.place_order(buyer)
    assert again.status_code == 201, again.text
    assert order_state(shop, again.json()["id"]) == ("new", "pending")
    assert shop.add_to_cart(buyer, product).status_code == 200
    assert shop.place_order(buyer).status_code == 201


def test_an_account_switched_off_meanwhile_places_no_order(shop, monkeypatch):
    product, buyer = shop.product(stock=5), shop.buyer()
    assert shop.add_to_cart(buyer, product).status_code == 200
    real = AsyncRedisService.get_cart

    async def _switched_off_meanwhile(self, user_id):
        shop.db.get(User, buyer.user_id).is_active = False
        shop.db.commit()
        return await real(self, user_id)

    monkeypatch.setattr(AsyncRedisService, "get_cart", _switched_off_meanwhile)

    refused = shop.place_order(buyer)

    assert refused.status_code == 403
    assert refused.json()["type"].endswith("account-inactive")
    assert shop.stock(product) == 5


def test_no_transaction_is_open_while_the_cart_is_read(shop, monkeypatch):
    buyer = shop.buyer()
    assert shop.add_to_cart(buyer, shop.product()).status_code == 200
    real = AsyncRedisService.get_cart
    routes_engine = async_engine.sync_engine
    events, seen = [], []

    async def _look(self, user_id):
        seen.append(events.count("begin") - events.count("end"))
        return await real(self, user_id)

    def _begun(connection):
        events.append("begin")

    def _ended(connection):
        events.append("end")

    monkeypatch.setattr(AsyncRedisService, "get_cart", _look)
    hooks = (("begin", _begun), ("commit", _ended), ("rollback", _ended))
    for name, hook in hooks:
        event.listen(routes_engine, name, hook)
    try:
        assert shop.place_order(buyer).status_code == 201
    finally:
        for name, hook in hooks:
            event.remove(routes_engine, name, hook)
    assert events, "no transaction was seen at all"
    assert seen == [0]


def test_a_zero_total_is_refused_in_a_currency_without_a_known_minimum(shop, monkeypatch):
    monkeypatch.setattr(settings, "STORE_CURRENCY", "UAH")
    product, buyer = shop.product(price="0.00"), shop.buyer()
    assert shop.add_to_cart(buyer, product).status_code == 200

    refused = shop.place_order(buyer)

    assert refused.status_code == 422
    assert "above zero" in refused.json()["detail"]
    assert shop.stock(product) == 10
