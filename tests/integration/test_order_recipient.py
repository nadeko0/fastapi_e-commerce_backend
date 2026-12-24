"""
An order keeps the name and phone it was placed with, like its address: they
are required at checkout, and without them nobody can tell from the order whom
to deliver it to.
"""
import pytest
from payment_support import USERS, Shop, reset_provider


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


def test_the_admin_sees_whom_an_order_is_for_as_it_was_placed(client, db_session):
    shop = Shop(client, db_session)
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product())
    assert (order["ship_to_name"], order["ship_to_phone"]) == ("Buyer One", "+15551234567")

    renamed = client.patch(f"{USERS}/me", headers=buyer.headers,
                           json={"full_name": "Someone Else", "phone": "+15557654321"})
    assert renamed.status_code == 200, renamed.text

    (seen,) = client.get("/api/v1/admin/orders",headers=shop.admin()).json()["items"]
    assert (seen["ship_to_name"], seen["ship_to_phone"]) == ("Buyer One", "+15551234567")
