import asyncio
from datetime import timedelta

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.core import database
from app.core.clock import utc_now
from app.models.user import User
from app.schemas.legal import ConsentUpdate
from app.schemas.user import ConsentType
from app.services.gdpr import GDPRService, consent_entry
from app.services.redis_async import AsyncRedisService

# The write methods take an AsyncSession. These tests open one from
# database.AsyncSessionLocal, which tests/conftest.py points at the test
# database (aiosqlite file / PostgreSQL), and run one scenario per
# asyncio.run(): the suite has no async test plugin, and the conftest async
# engine uses NullPool so a connection never outlives its loop.


def _run(scenario):
    """Run `async def scenario(session)` on a fresh loop with its own session."""

    async def runner():
        async with database.AsyncSessionLocal() as session:
            return await scenario(session)

    return asyncio.run(runner())


async def _make_user(session, email="gdpr.user@example.com", **overrides):
    defaults = {
        "email": email,
        "hashed_password": "hashed",
        "full_name": "GDPR User",
        "gdpr_consent": True,
        "privacy_policy_accepted": True,
        "marketing_consent": False,
        "consent_history": [consent_entry(ConsentType.PRIVACY_POLICY, True, utc_now(), None, None)],
        "is_active": True,
        "created_at": utc_now(),
    }
    defaults.update(overrides)
    user = User(**defaults)
    session.add(user)
    await session.commit()
    return await _with_history(session, user)


async def _with_history(session, user):
    """`user` as stored, with the deferred column the consent routes undefer."""
    await session.refresh(user)
    await session.refresh(user, ["consent_history"])
    return user


def test_update_user_consent_updates_fields_and_history():
    async def scenario(session):
        user = await _make_user(session)
        result = await GDPRService(session).update_user_consent(
            user=user,
            consent_update=ConsentUpdate(marketing_consent=True, privacy_policy_accepted=True),
            ip_address="1.2.3.4",
            user_agent="pytest",
        )
        await _with_history(session, user)
        return result, user.marketing_consent, list(user.consent_history)

    result, marketing, history = _run(scenario)

    assert result == {"marketing": True, "privacy_policy": True}
    assert marketing is True
    assert [e["type"] for e in history] == ["privacy_policy", "marketing"]


def test_update_user_consent_no_changes_adds_no_history_entry():
    async def scenario(session):
        user = await _make_user(session, marketing_consent=True, privacy_policy_accepted=True)
        await GDPRService(session).update_user_consent(
            user=user,
            consent_update=ConsentUpdate(marketing_consent=True, privacy_policy_accepted=True),
        )
        return (await _with_history(session, user)).consent_history

    assert [e["type"] for e in _run(scenario)] == ["privacy_policy"]


def test_process_data_export_queues_the_build_and_the_received_mail(monkeypatch, export_builds):
    sent = []
    monkeypatch.setattr(
        "app.services.email.send_gdpr_request_received",
        lambda *a, **k: sent.append("received"),
    )

    async def scenario(session):
        user = await _make_user(session)
        tasks = BackgroundTasks()
        request_id = await GDPRService(session).process_data_export(user, tasks)
        # Queued, not sent: they go out after the response.
        queued = list(sent)
        await tasks()
        return user.id, request_id, queued

    user_id, request_id, queued = _run(scenario)

    assert request_id.startswith("export_") and len(request_id) == len("export_") + 32
    assert export_builds == [(user_id, request_id)]
    assert queued == []
    assert sent == ["received"]


def test_process_data_deletion_deactivates_user_and_sends_emails(monkeypatch):
    sent = []
    monkeypatch.setattr(
        "app.services.email.send_gdpr_request_received",
        lambda *a, **k: sent.append("received"),
    )
    monkeypatch.setattr(
        "app.services.email.send_gdpr_deletion_confirmation",
        lambda *a, **k: sent.append("confirmed"),
    )

    async def scenario(session):
        user = await _make_user(session)
        tasks = BackgroundTasks()
        request_id = await GDPRService(session).process_data_deletion(
            user, AsyncRedisService(), tasks
        )
        queued = list(sent)
        await tasks()
        return user.id, request_id, user.is_active, user.data_deletion_requested, queued

    user_id, request_id, is_active, requested, queued = _run(scenario)

    assert request_id.startswith(f"deletion_{user_id}_")
    assert is_active is False
    assert requested is True
    assert queued == []
    assert sent == ["received", "confirmed"]


# The pure methods need no session at all: the service is built without one,
# as the consent-status and data-retention routes do.


def test_get_consent_status_returns_current_state():
    user = User(
        email="a@example.com",
        hashed_password="h",
        marketing_consent=True,
        privacy_policy_accepted=True,
        consent_history=[],
    )

    status = GDPRService().get_consent_status(user)

    assert status["marketing_consent"] is True
    assert status["privacy_policy_accepted"] is True
    assert status["consent_history"] == []


def test_validate_retention_period_true_when_recent():
    assert GDPRService().validate_retention_period(User(created_at=utc_now())) is True


def test_validate_retention_period_false_when_expired():
    user = User(created_at=utc_now() - timedelta(days=1000), data_retention_period=365)

    assert GDPRService().validate_retention_period(user) is False


def test_validate_retention_period_true_when_no_created_at():
    assert GDPRService().validate_retention_period(User(created_at=None)) is True


# --- failure paths: nothing half-done, and a clear 500 ----------------------


def test_the_first_acknowledgement_of_the_policy_is_recorded_with_its_date():
    async def scenario(session):
        # As an account from before the version was recorded.
        old = {"type": "privacy_policy", "granted": True, "timestamp": utc_now().isoformat()}
        user = await _make_user(session, consent_history=[old])
        result = await GDPRService(session).update_user_consent(
            user=user,
            consent_update=ConsentUpdate(marketing_consent=False, privacy_policy_accepted=True),
            ip_address="1.2.3.4",
        )
        await _with_history(session, user)
        return result, user.privacy_policy_accepted_date, list(user.consent_history)

    result, accepted_date, history = _run(scenario)

    assert result == {"marketing": False, "privacy_policy": True}
    assert accepted_date is not None
    assert [(e["type"], e["granted"], e.get("ip_address")) for e in history] == [
        ("privacy_policy", True, None), ("privacy_policy", True, "1.2.3.4"),
    ]


def _commit_fails(monkeypatch, session):
    """Make the session's commit raise; return the record of rollbacks."""
    rolled_back = []
    original_rollback = session.rollback

    async def broken_commit():
        raise RuntimeError("database gone")

    async def recording_rollback():
        rolled_back.append(True)
        await original_rollback()

    monkeypatch.setattr(session, "commit", broken_commit)
    monkeypatch.setattr(session, "rollback", recording_rollback)
    return rolled_back


def test_a_consent_update_that_cannot_be_stored_is_rolled_back_and_a_500(monkeypatch):
    async def scenario(session):
        user = await _make_user(session)
        rolled_back = _commit_fails(monkeypatch, session)
        with pytest.raises(HTTPException) as error:
            await GDPRService(session).update_user_consent(
                user=user,
                consent_update=ConsentUpdate(marketing_consent=True, privacy_policy_accepted=True),
            )
        return error.value, rolled_back

    error, rolled_back = _run(scenario)

    assert error.status_code == 500
    assert error.detail == "Failed to update consent preferences"
    assert rolled_back == [True]


def test_an_export_request_that_cannot_be_stored_is_a_500_and_sends_nothing(monkeypatch, export_builds):
    async def scenario(session):
        user = await _make_user(session)
        _commit_fails(monkeypatch, session)
        tasks = BackgroundTasks()
        with pytest.raises(HTTPException) as error:
            await GDPRService(session).process_data_export(user, tasks)
        return error.value, tasks.tasks

    error, queued = _run(scenario)

    assert error.status_code == 500
    assert error.detail == "Failed to process data export request"
    assert queued == []
    assert export_builds == []


def test_a_deletion_request_that_cannot_be_stored_leaves_the_account_as_it_was(monkeypatch):
    monkeypatch.setattr("app.services.email.send_gdpr_request_received", lambda *a: True)

    async def scenario(session):
        user = await _make_user(session)
        user_id = user.id
        rolled_back = _commit_fails(monkeypatch, session)
        with pytest.raises(HTTPException) as error:
            await GDPRService(session).process_data_deletion(
                user, AsyncRedisService(), BackgroundTasks()
            )
        # The rollback expired the user; a fresh read shows what is stored.
        stored = await session.get(User, user_id, populate_existing=True)
        return error.value, rolled_back, stored.is_active, stored.data_deletion_requested

    error, rolled_back, is_active, requested = _run(scenario)

    assert error.status_code == 500
    assert error.detail == "Failed to process deletion request"
    assert rolled_back == [True]
    assert is_active is True
    assert requested is False
