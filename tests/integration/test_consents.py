"""
What the customer agrees to and what they are only told.

An account and its orders are processed for a contract and by law, so there is
no consent to ask for or to take back there (GDPR Art. 6(1)(b) and (c), 7(4)):
the privacy policy is acknowledged, in the version in force. Marketing is the
one consent.
"""
import pytest
from sqlalchemy import event
from test_registration_and_verification import _login, _registration, _stored

from app.core import database

USERS = "/api/v1/users"
LEGAL = "/api/v1/legal"


@pytest.fixture
def headers(client):
    assert client.post(f"{USERS}/register", json=_registration()).status_code == 202
    return _login(client)


def _entries(user):
    return [(e["type"], e["granted"], e["privacy_policy_version"]) for e in user.consent_history]


@pytest.mark.parametrize("sent", [{}, {"gdpr_consent": False}, {"gdpr_consent": True}], ids=["left-out", "false", "true"])
def test_registration_asks_for_no_consent_to_processing(client, db_session, sent):
    body = _registration()
    del body["gdpr_consent"]

    response = client.post(f"{USERS}/register", json={**body, **sent})

    assert response.status_code == 202, response.text
    user = _stored(db_session)
    assert [e["type"] for e in user.consent_history] == ["privacy_policy", "marketing"]
    assert (user.gdpr_consent, user.gdpr_consent_date) == (False, None)


def test_a_null_marketing_consent_at_registration_is_recorded_as_refused(client):
    # The null went into the history, which the status route cannot answer.
    response = client.post(f"{USERS}/register", json={**_registration(), "marketing_consent": None})
    assert response.status_code == 202, response.text

    status = client.get(f"{LEGAL}/consent-status", headers=_login(client))

    assert status.status_code == 200
    assert status.json()["marketing_consent"] is False
    assert status.json()["consent_history"][-1]["granted"] is False


def test_the_privacy_policy_cannot_be_withdrawn(client, db_session, headers):
    before = _entries(_stored(db_session))

    response = client.post(f"{LEGAL}/consent", headers=headers,
                           json={"marketing_consent": True, "privacy_policy_accepted": False})

    assert response.status_code == 422
    assert response.json()["errors"][0]["loc"] == ["body", "privacy_policy_accepted"]
    user = _stored(db_session)
    assert user.privacy_policy_accepted is True
    assert _entries(user) == before


def test_marketing_can_be_changed_without_naming_the_policy(client, db_session, headers):
    response = client.post(f"{LEGAL}/consent", headers=headers, json={"marketing_consent": True})

    assert response.status_code == 200, response.text
    assert response.json()["updated_consents"] == {"marketing": True, "privacy_policy": True}
    assert _entries(_stored(db_session))[-1][:2] == ("marketing", True)


def test_a_new_version_of_the_policy_is_acknowledged_once(client, db_session, headers, monkeypatch):
    monkeypatch.setattr("app.services.gdpr.privacy_policy_version", lambda: "9.9")
    registered = _entries(_stored(db_session))
    body = {"marketing_consent": False, "privacy_policy_accepted": True}

    for _ in range(2):
        assert client.post(f"{LEGAL}/consent", headers=headers, json=body).status_code == 200

    assert _entries(_stored(db_session)) == [*registered, ("privacy_policy", True, "9.9")]


def test_only_the_routes_that_need_the_consent_history_read_it(client, headers):
    # It grows with every change, and the user is read on every request.
    sent = []

    def record(conn, cursor, statement, parameters, context, executemany):
        sent.append(statement)

    engine = database.AsyncSessionLocal.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        assert client.get(f"{USERS}/me", headers=headers).status_code == 200
        assert sent and not [s for s in sent if "consent_history" in s]
        history = client.get(f"{LEGAL}/consent-status", headers=headers).json()["consent_history"]
        assert [e["type"] for e in history] == ["privacy_policy", "marketing"]
    finally:
        event.remove(engine, "before_cursor_execute", record)
