"""
What must not outlive its use: the export of an account erased while it was
being built, and the content of Stripe events applied long ago.
"""
from datetime import timedelta

import pytest
from payment_support import Shop, reset_provider

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.models.payment import WebhookEvent
from app.models.user import User
from app.services.gdpr_export import export_path
from app.services.stripe_event_redaction import PAYLOAD_KEPT_FOR

LEGAL = f"{settings.API_V1_STR}/legal"


@pytest.fixture
def shop(client, db_session, tasks_db, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "GDPR_EXPORT_DIR", tmp_path / "exports")
    reset_provider()
    yield Shop(client, db_session)
    reset_provider()


def test_the_export_of_an_account_erased_while_it_was_built_is_not_kept(shop, monkeypatch):
    buyer = shop.buyer()
    request_id = "export_0123456789abcdef0123456789abcdef"
    user = shop.db.get(User, buyer.user_id)
    user.data_export_requests = [{
        "request_id": request_id, "requested_at": utc_now().isoformat(),
        "status": "building", "expires_at": None,
    }]
    shop.db.commit()
    mails = []
    monkeypatch.setattr(tasks, "send_gdpr_export_ready", lambda *a, **k: mails.append(a))
    real = tasks.build_export

    def erased_meanwhile(db, user_id, export_id):
        erased = shop.client.post(f"{LEGAL}/data-request", headers=buyer.headers,
                                  json={"request_type": "deletion", "password": "Str0ngPass1"})
        assert erased.status_code == 200, erased.text
        real(db, user_id, export_id)
        assert export_path(export_id).exists()

    monkeypatch.setattr(tasks, "build_export", erased_meanwhile)

    assert tasks.build_gdpr_export(buyer.user_id, request_id) == "gone"

    assert not export_path(request_id).exists()
    assert mails == []


def _event(shop, name, status, age):
    then = utc_now() - age
    shop.db.add(WebhookEvent(
        event_id=name, event_type="payment_intent.succeeded", payload='{"id": "x"}', status=status,
        processed_at=then if status == "processed" else None, created_at=then, updated_at=then,
    ))
    shop.db.commit()


def test_an_event_applied_long_ago_keeps_its_row_but_not_its_content(shop, monkeypatch):
    monkeypatch.setattr(tasks, "PURGE_BATCH_SIZE", 2)
    old, recent = PAYLOAD_KEPT_FOR + timedelta(days=1), PAYLOAD_KEPT_FOR - timedelta(days=1)
    for n in range(3):
        _event(shop, f"evt_old_{n}", "processed", old)
    _event(shop, "evt_recent", "processed", recent)
    _event(shop, "evt_failed", "failed", old)  # an admin can still replay it

    assert tasks.cleanup_old_stripe_events() == 3
    assert tasks.cleanup_old_stripe_events() == 0

    shop.db.expire_all()
    kept = {e.event_id: e.payload is not None for e in shop.db.query(WebhookEvent)}
    assert kept == {
        "evt_old_0": False, "evt_old_1": False, "evt_old_2": False,
        "evt_recent": True, "evt_failed": True,
    }


def test_the_cleanup_of_old_events_runs_every_day():
    entry = tasks.celery.conf.beat_schedule["cleanup-old-stripe-events"]
    assert entry["task"] in tasks.celery.tasks
    assert entry["schedule"] == tasks.crontab(hour=3, minute=5)
