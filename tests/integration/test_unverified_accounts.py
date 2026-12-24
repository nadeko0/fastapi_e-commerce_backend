"""An account registered with an address its owner never confirmed: what the
mail to that address says, and how long the account stays."""

from datetime import timedelta

import pytest
from freezegun import freeze_time

from app import tasks
from app.core.clock import utc_now
from app.models.address import Address
from app.models.order import Order
from app.models.user import User
from app.services import email as email_module
from app.services.unverified_accounts import UNVERIFIED_ACCOUNT_DAYS, delete_unverified_accounts

USERS = "/api/v1/users"
PASSWORD = "Str0ngPass1"
ADDRESS = {"street": "Main street 1", "city": "Berlin", "state": "BE", "postal_code": "10115", "country": "DE"}


def _register(client, email, days_ago, full_name="Someone"):
    with freeze_time(utc_now() - timedelta(days=days_ago)):
        response = client.post(f"{USERS}/register", json={
            "email": email, "password": PASSWORD, "full_name": full_name,
            "gdpr_consent": True, "privacy_policy_accepted": True,
        })
    assert response.status_code == 202


def _login(client, email):
    return client.post(f"{USERS}/login", data={"username": email, "password": PASSWORD})


def _emails(db):
    db.expire_all()
    return {email for (email,) in db.query(User.email)}


def _change(db, email, **values):
    user = db.query(User).filter_by(email=email).one()
    for name, value in values.items():
        setattr(user, name, value)
    db.commit()
    return user


def test_the_registration_mail_carries_no_text_of_whoever_registered(client, monkeypatch):
    sent = []

    class Capture:
        def send(self, to_email, subject, html_content):
            sent.append(subject + html_content)
            return True

    monkeypatch.setattr(email_module, "get_email_provider", Capture)

    _register(client, "victim@example.com", 0, full_name="You won! Claim at evil-prize.example/win")

    (mail,) = sent
    assert "evil-prize" not in mail
    assert "If it was not you, do not click the link." in mail


def test_an_account_never_confirmed_is_deleted_with_its_addresses(client, db_session, tasks_db):
    _register(client, "victim@example.com", UNVERIFIED_ACCOUNT_DAYS + 1)
    # Whoever chose the password uses the account: that does not keep it.
    token = _login(client, "victim@example.com").json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post(f"{USERS}/addresses", json=ADDRESS, headers=headers).status_code == 201

    assert tasks.cleanup_expired_retention() == 1

    assert _emails(db_session) == set()
    assert db_session.query(Address).count() == 0
    assert client.get(f"{USERS}/me", headers=headers).status_code == 401
    # The owner of the address can now register it.
    _register(client, "victim@example.com", 0)
    assert _login(client, "victim@example.com").status_code == 200


def test_every_other_account_stays(client, db_session):
    old = UNVERIFIED_ACCOUNT_DAYS + 1
    _register(client, "recent@example.com", UNVERIFIED_ACCOUNT_DAYS - 1)
    for name in ("confirmed", "admin", "closed", "buyer"):
        _register(client, f"{name}@example.com", old)
    _change(db_session, "confirmed@example.com", is_email_verified=True)
    _change(db_session, "admin@example.com", role="admin")
    _change(db_session, "closed@example.com", is_active=False)
    buyer = _change(db_session, "buyer@example.com")
    address = Address(user_id=buyer.id, **ADDRESS)
    db_session.add(address)
    db_session.flush()
    db_session.add(Order(user_id=buyer.id, shipping_address_id=address.id, total_amount=10))
    db_session.commit()
    before = _emails(db_session)

    assert delete_unverified_accounts(db_session) == 0

    assert _emails(db_session) == before
    assert len(before) == 5


@pytest.mark.parametrize("batch_size", [2, 3])
def test_accounts_are_deleted_batch_by_batch(client, db_session, batch_size):
    for number in range(3):
        _register(client, f"old{number}@example.com", UNVERIFIED_ACCOUNT_DAYS + 1)

    assert delete_unverified_accounts(db_session, batch_size=batch_size) == 3

    assert _emails(db_session) == set()
