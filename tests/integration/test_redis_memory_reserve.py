"""Carts leave part of Redis's memory to everything else.

Redis refuses every write once maxmemory is reached (noeviction). Guest carts,
which anyone can make, could fill it, and then nobody could log in: the
failed-login count fails closed. fakeredis has no INFO, so the figures are given
here; the rest is the real path from the route to the stored cart."""

import logging

import fakeredis
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app
from app.models.category import Category
from app.models.product import Product
from app.schemas.cart import GUEST_CART_KEY_PREFIX

CART = f"{settings.API_V1_STR}/cart"
MAXMEMORY = 64 * 1024 * 1024


@pytest.fixture
def product(db_session):
    category = Category(name="Electronics", level=0, path=[])
    db_session.add(category)
    db_session.flush()
    product = Product(
        name="Widget", description="A widget", price="9.99", stock_quantity=100,
        images=[], characteristics={}, category_id=category.id,
    )
    db_session.add(product)
    db_session.commit()
    return product


@pytest.fixture
def redis_memory(monkeypatch):
    def use(share, maxmemory=MAXMEMORY):
        async def info(self, section):
            assert section == "memory"
            return {"used_memory": int(MAXMEMORY * share), "maxmemory": maxmemory}

        monkeypatch.setattr(fakeredis.FakeAsyncRedis, "info", info, raising=False)

    return use


def _add(client, product):
    return client.post(f"{CART}/items", json={"product_id": product.id})


def test_nothing_is_added_to_carts_once_their_share_is_used(
    client, product, redis_memory, fake_redis, caplog, valid_registration_payload
):
    redis_memory(0.81)

    with caplog.at_level(logging.ERROR, logger="app.services.redis_async"):
        refused = _add(client, product)

    assert refused.status_code == 503
    assert refused.headers["Retry-After"] == "5"
    assert list(fake_redis.scan_iter(f"{GUEST_CART_KEY_PREFIX}*")) == []
    assert "over 80% of maxmemory" in caplog.text

    # What the reserve is for.
    account = valid_registration_payload
    client.post(f"{settings.API_V1_STR}/users/register", json=account)
    login = client.post(
        f"{settings.API_V1_STR}/users/login",
        data={"username": account["email"], "password": account["password"]},
    )
    assert login.status_code == 200


@pytest.mark.parametrize("memory", [(0.79,), (5.0, 0)], ids=["below the share", "no maxmemory"])
def test_carts_grow_while_there_is_memory_for_them(client, product, redis_memory, memory):
    redis_memory(*memory)

    assert _add(client, product).status_code == 200


def test_a_full_redis_still_lets_a_cart_shrink(client, product, redis_memory):
    visitor = TestClient(app, base_url="https://testserver")  # the cookie is Secure
    redis_memory(0.5)
    assert _add(visitor, product).status_code == 200
    redis_memory(0.99)

    assert visitor.delete(f"{CART}/items/{product.id}").status_code == 200
