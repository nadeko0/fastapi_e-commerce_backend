"""A login after BCRYPT_ROUNDS was raised stores the password at the new cost."""

import pytest

from app.api.v1.users import auth
from app.core.config import settings
from app.core.security import get_password_hash
from app.models.user import User

USERS = "/api/v1/users"
EMAIL = "old.hash@example.com"
PASSWORD = "Str0ngPass1"
CONFIGURED = settings.BCRYPT_ROUNDS + 1


@pytest.fixture
def account(client, monkeypatch):
    """Registered at the old cost; BCRYPT_ROUNDS is one higher since."""
    client.post(f"{USERS}/register", json={
        "email": EMAIL, "password": PASSWORD, "gdpr_consent": True, "privacy_policy_accepted": True,
    })
    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", CONFIGURED)


def _login(client, password=PASSWORD):
    return client.post(f"{USERS}/login", data={"username": EMAIL, "password": password})


def _hash(db_session):
    db_session.expire_all()
    return db_session.query(User).filter_by(email=EMAIL).one().hashed_password


def _rounds(hashed_password):
    return int(hashed_password.split("$")[2])


def test_a_login_stores_the_password_at_the_configured_cost(client, account, db_session):
    assert _rounds(_hash(db_session)) == CONFIGURED - 1

    assert _login(client).status_code == 200

    stronger = _hash(db_session)
    assert _rounds(stronger) == CONFIGURED
    assert _login(client).status_code == 200
    assert _hash(db_session) == stronger  # made once


def test_a_refused_login_and_a_lower_setting_leave_the_hash_alone(
    client, account, db_session, monkeypatch
):
    before = _hash(db_session)
    assert _login(client, "Wr0ngPassword").status_code == 401
    assert _hash(db_session) == before

    monkeypatch.setattr(settings, "BCRYPT_ROUNDS", CONFIGURED - 1)
    assert _login(client).status_code == 200
    assert _hash(db_session) == before


@pytest.mark.parametrize(
    "stored_meanwhile, status",
    [(PASSWORD, 200), ("An0therPass2", 401)],
    ids=["another login made a stronger hash", "the password was reset"],
)
def test_a_hash_replaced_during_the_login(
    client, account, db_session, monkeypatch, stored_meanwhile, status
):
    replaced = get_password_hash(stored_meanwhile)
    hash_password = auth.get_password_hash_async

    async def another_request_is_first(password):
        user = db_session.query(User).filter_by(email=EMAIL).one()
        user.hashed_password = replaced
        db_session.commit()
        return await hash_password(password)

    monkeypatch.setattr(auth, "get_password_hash_async", another_request_is_first)

    assert _login(client).status_code == status

    assert _hash(db_session) == replaced
