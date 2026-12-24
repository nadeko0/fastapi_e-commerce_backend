"""Changing the password while logged in, and what the owner is told whenever
the password changes."""

import logging

import pytest

from app.core.config import settings
from app.core.security import async_redis_service, generate_password_reset_token
from app.models.user import User
from app.services import email as email_module

USERS = "/api/v1/users"
EMAIL = "owner@example.com"
OLD = "Str0ngPass1"
NEW = "An0therPass2"


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    class Capture:
        def send(self, to_email, subject, html_content):
            sent.append((to_email, subject))
            return True

    monkeypatch.setattr(email_module, "get_email_provider", Capture)
    return sent


@pytest.fixture
def account(client, outbox):
    client.post(f"{USERS}/register", json={
        "email": EMAIL, "password": OLD, "full_name": "Owner",
        "gdpr_consent": True, "privacy_policy_accepted": True,
    })
    outbox.clear()


def _login(client, password):
    return client.post(f"{USERS}/login", data={"username": EMAIL, "password": password})


def _bearer(tokens):
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def _change(client, tokens, current=OLD, new=NEW):
    return client.post(
        f"{USERS}/me/password", headers=_bearer(tokens),
        json={"current_password": current, "new_password": new},
    )


def _user(db_session):
    db_session.expire_all()
    return db_session.query(User).filter_by(email=EMAIL).one()


def test_the_password_changes_every_session_ends_and_the_owner_is_told(client, account, outbox, caplog):
    here, elsewhere = _login(client, OLD).json(), _login(client, OLD).json()

    with caplog.at_level(logging.INFO, logger="app.audit"):
        assert _change(client, here).status_code == 200

    for tokens in (here, elsewhere):
        assert client.get(f"{USERS}/me", headers=_bearer(tokens)).status_code == 401
        refresh = client.post(f"{USERS}/refresh", json={"refresh_token": tokens["refresh_token"]})
        assert refresh.status_code == 401
    assert _login(client, OLD).status_code == 401
    assert _login(client, NEW).status_code == 200
    assert outbox == [(EMAIL, "Your password was changed")]
    assert "password.changed" in [getattr(record, "event", None) for record in caplog.records]


def test_a_wrong_current_password_changes_nothing(client, account, outbox):
    tokens = _login(client, OLD).json()

    assert _change(client, tokens, current="Wr0ngPassword").status_code == 401

    assert client.get(f"{USERS}/me", headers=_bearer(tokens)).status_code == 200
    assert _login(client, OLD).status_code == 200
    assert outbox == []


def test_guessing_the_current_password_is_locked_out_like_a_login(client, account, monkeypatch):
    tokens = _login(client, OLD).json()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "RATE_LIMIT_LOGIN_FAILURES_PER_EMAIL_AND_ADDRESS", "3/15 minutes")

    guesses = [_change(client, tokens, current=f"Wr0ngPassword{i}").status_code for i in range(3)]

    assert guesses == [401, 401, 401]
    assert _change(client, tokens).status_code == 429


@pytest.mark.parametrize("new", ["short", "iloveyou", EMAIL])
def test_a_bad_new_password_is_422_and_changes_nothing(client, account, new):
    tokens = _login(client, OLD).json()

    assert _change(client, tokens, new=new).status_code == 422

    assert client.get(f"{USERS}/me", headers=_bearer(tokens)).status_code == 200


def test_a_password_changed_by_another_request_meanwhile_is_not_overwritten(
    client, account, db_session, monkeypatch
):
    tokens = _login(client, OLD).json()
    record = async_redis_service.setex

    async def another_request_wins(*args):
        user = _user(db_session)
        user.hashed_password = "changed-by-another-request"
        db_session.commit()
        return await record(*args)

    monkeypatch.setattr(async_redis_service, "setex", another_request_wins)

    assert _change(client, tokens).status_code == 401

    assert _user(db_session).hashed_password == "changed-by-another-request"


def test_changing_the_password_needs_a_login(client):
    body = {"current_password": OLD, "new_password": NEW}

    assert client.post(f"{USERS}/me/password", json=body).status_code == 401


def test_the_owner_is_told_about_a_reset(client, account, outbox, db_session):
    user = _user(db_session)
    token = generate_password_reset_token(user.email, user.hashed_password)

    response = client.post(
        f"{USERS}/password/reset/confirm", json={"token": token, "new_password": NEW}
    )

    assert response.status_code == 200
    assert outbox == [(EMAIL, "Your password was changed")]


def test_a_deactivated_account_gets_no_reset_link(client, account, outbox, db_session):
    active = client.post(f"{USERS}/password/reset", json={"email": EMAIL})
    assert outbox == [(EMAIL, "Password Reset Request")]
    outbox.clear()
    _user(db_session).is_active = False
    db_session.commit()

    deactivated = client.post(f"{USERS}/password/reset", json={"email": EMAIL})

    assert outbox == []
    assert (deactivated.status_code, deactivated.json()) == (active.status_code, active.json())
