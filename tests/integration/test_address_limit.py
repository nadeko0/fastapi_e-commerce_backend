"""A user holds a bounded number of addresses.

There was no bound, and creating one loaded every other: an account without
even a verified email could add thousands, each slower than the last."""

import pytest
from payment_support import Outbox, Shop
from sqlalchemy import event

from app.api.v1.users.addresses import MAX_ADDRESSES_PER_USER
from app.core.config import settings
from app.models.address import Address

ADDRESSES = f"{settings.API_V1_STR}/users/addresses"


def _address(number):
    return {
        "street": f"{number} Elm Street",
        "city": "Gotham",
        "state": "NY",
        "postal_code": "10002",
        "country": "US",
    }


@pytest.fixture
def shop(client, db_session, monkeypatch):
    Outbox(monkeypatch)
    return Shop(client, db_session)


@pytest.fixture
def full_address_book(shop, db_session):
    """A buyer (who has one address) filled up to the limit."""
    buyer = shop.buyer()
    user_id = db_session.get(Address, buyer.address_id).user_id
    db_session.add_all(
        Address(user_id=user_id, **_address(n)) for n in range(MAX_ADDRESSES_PER_USER - 1)
    )
    db_session.commit()
    return buyer


def test_an_address_past_the_limit_is_409_until_one_is_deleted(shop, full_address_book):
    buyer = full_address_book

    refused = shop.client.post(ADDRESSES, json=_address("one more"), headers=buyer.headers)

    assert refused.status_code == 409, refused.text
    assert str(MAX_ADDRESSES_PER_USER) in refused.json()["detail"]
    listed = shop.client.get(ADDRESSES, headers=buyer.headers).json()
    assert listed["total"] == MAX_ADDRESSES_PER_USER

    shop.client.delete(f"{ADDRESSES}/{buyer.address_id}", headers=buyer.headers)
    accepted = shop.client.post(ADDRESSES, json=_address("one more"), headers=buyer.headers)
    assert accepted.status_code == 201, accepted.text


def test_creating_an_address_does_not_load_the_others(shop, full_address_book):
    buyer = full_address_book
    shop.client.delete(f"{ADDRESSES}/{buyer.address_id}", headers=buyer.headers)
    loaded = []

    def note(target, _context):
        loaded.append(target.id)

    event.listen(Address, "load", note)
    try:
        response = shop.client.post(ADDRESSES, json=_address("one more"), headers=buyer.headers)
    finally:
        event.remove(Address, "load", note)

    assert response.status_code == 201, response.text
    assert loaded == []
