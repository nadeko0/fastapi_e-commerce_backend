"""GDPR erasure and export: what a request touches and what it must leave alone.

Several accounts are present in every test, so a query that lost its
user or role filter would change somebody else's data.
"""

import json
import os
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from starlette.requests import Request
from test_gdpr_export_archive import _create_user
from test_order_expiry import _order, _place, _stock
from test_orders import (
    CART_PREFIX,
    ORDERS_PREFIX,
    USERS_PREFIX,
    _auth_headers,
    _checkout_ready_buyer,
    _login,
    _make_admin,
    _make_category,
    _make_product,
    _with_idempotency_key,
)

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.models.address import Address
from app.models.order import Order
from app.models.user import User
from app.services.gdpr import (
    CONSENT_USER_AGENT_MAX,
    EXPORT_BUILD_TIMEOUT,
    consent_user_agent,
    export_state,
)
from app.services.gdpr_export import (
    delete_expired_exports,
    export_path,
    has_export_request,
    update_export_status,
)
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import CheckoutSessionStatus

LEGAL = "/api/v1/legal"
PASSWORD = "Str0ngPass1"
ADMIN_PASSWORD = "AdminPass1"


@pytest.fixture
def gdpr_mails(monkeypatch):
    """The arguments of every GDPR mail handed to the background tasks."""
    mails = {"received": [], "deletion": []}
    monkeypatch.setattr(
        "app.services.email.send_gdpr_request_received",
        lambda *args: mails["received"].append(args),
    )
    monkeypatch.setattr(
        "app.services.email.send_gdpr_deletion_confirmation",
        lambda *args: mails["deletion"].append(args),
    )
    monkeypatch.setattr("app.api.v1.orders.create.send_order_received_email", lambda *a, **k: True)
    return mails


def _data_request(client, token, request_type, password=PASSWORD):
    body = {"request_type": request_type}
    if request_type == "deletion":
        body["password"] = password
    return client.post(f"{LEGAL}/data-request", json=body, headers=_auth_headers(token))


# --- erasure: whose orders it cancels --------------------------------------


def test_erasing_one_account_leaves_the_new_orders_of_another_account_alone(
    client, db_session, gdpr_mails
):
    token_a, order_a, product_a, _ = _place(client, db_session, email="erased@example.com")
    _, order_b, product_b, _ = _place(client, db_session, email="bystander@example.com")

    assert _data_request(client, token_a, "deletion").status_code == 200

    assert _order(db_session, order_a["id"]).status == "cancelled"
    assert _stock(db_session, product_a) == 10
    bystander = _order(db_session, order_b["id"])
    assert (bystander.status, bystander.payment_status) == ("new", "pending")
    assert _stock(db_session, product_b) == 7


def test_erasure_closes_the_open_payment_attempts_of_every_cancelled_order(
    client, db_session, gdpr_mails
):
    token, address_id = _checkout_ready_buyer(client, db_session, email="twoorders@example.com")
    category = _make_category(db_session)
    session_ids = []
    for _ in range(2):
        product = _make_product(db_session, category.id, stock=10)
        client.post(
            f"{CART_PREFIX}/items",
            json={"product_id": product.id, "quantity": 1},
            headers=_auth_headers(token),
        )
        order = client.post(
            ORDERS_PREFIX,
            json={"shipping_address_id": address_id},
            headers=_with_idempotency_key(_auth_headers(token)),
        ).json()
        opened = client.post(
            f"{ORDERS_PREFIX}/{order['id']}/checkout-session",
            headers=_with_idempotency_key(_auth_headers(token)),
        )
        assert opened.status_code == 200, opened.text
        session_ids.append(opened.json()["checkout_session_id"])

    assert _data_request(client, token, "deletion").status_code == 200

    provider = StripePaymentProvider()
    assert [provider.retrieve_checkout_session(sid).status for sid in session_ids] == [
        CheckoutSessionStatus.EXPIRED,
        CheckoutSessionStatus.EXPIRED,
    ]


# --- erasure: the last administrator ---------------------------------------


def _inactive_admin(db_session, email):
    admin = _make_admin(db_session, email=email)
    admin.is_active = False
    db_session.commit()
    return admin


def test_the_only_active_administrator_is_not_erased_whoever_else_exists(client, db_session, gdpr_mails):
    _make_admin(db_session, email="lastadmin@example.com")
    _inactive_admin(db_session, "retired.admin@example.com")
    _checkout_ready_buyer(client, db_session, email="plain.customer@example.com")
    token = _login(client, "lastadmin@example.com", ADMIN_PASSWORD)

    response = _data_request(client, token, "deletion", password=ADMIN_PASSWORD)

    assert response.status_code == 409
    db_session.expire_all()
    assert db_session.query(User).filter_by(email="lastadmin@example.com").one().is_active is True


def test_an_administrator_is_erased_when_another_active_administrator_remains(client, db_session, gdpr_mails):
    _make_admin(db_session, email="leaving.admin@example.com")
    _make_admin(db_session, email="staying.admin@example.com")
    token = _login(client, "leaving.admin@example.com", ADMIN_PASSWORD)

    response = _data_request(client, token, "deletion", password=ADMIN_PASSWORD)

    assert response.status_code == 200, response.text
    db_session.expire_all()
    assert db_session.query(User).filter_by(email="leaving.admin@example.com").one().is_active is False


# --- the confirmation mails carry the request's id --------------------------


@pytest.mark.parametrize("request_type, days", [("deletion", 8), ("export", 1)])
def test_the_response_estimates_when_the_request_will_be_done(
    client, db_session, gdpr_mails, monkeypatch, request_type, days
):
    monkeypatch.setattr(settings, "DATA_DELETION_GRACE_PERIOD_DAYS", 7)
    token, _ = _checkout_ready_buyer(client, db_session, email=f"eta.{request_type}@example.com")

    before = utc_now()
    response = _data_request(client, token, request_type)

    estimate = datetime.fromisoformat(response.json()["estimated_completion_time"])
    assert timedelta(days=days) <= estimate - before < timedelta(days=days, minutes=1)


def test_the_deletion_mails_name_the_request_id_the_client_got(client, db_session, gdpr_mails):
    token, _ = _checkout_ready_buyer(client, db_session, email="mailed.erasure@example.com")

    response = _data_request(client, token, "deletion")

    request_id = response.json()["request_id"]
    assert gdpr_mails["received"] == [("mailed.erasure@example.com", "deletion", request_id)]
    assert gdpr_mails["deletion"] == [("mailed.erasure@example.com", request_id)]


def test_an_account_with_earlier_exports_gets_the_id_of_its_deletion_request(
    client, db_session, gdpr_mails, tmp_path, monkeypatch
):
    # The erasure removes the account's export archives in a loop; the id the
    # client and both mails get must still be the deletion's, not an export's.
    monkeypatch.setattr(settings, "GDPR_EXPORT_DIR", tmp_path / "exports")
    token, _ = _checkout_ready_buyer(client, db_session, email="exported.then.erased@example.com")
    user = db_session.query(User).filter_by(email="exported.then.erased@example.com").one()
    export_id = "export_" + "7" * 32
    user.data_export_requests = [_export_entry(export_id, "ready", utc_now(), utc_now())]
    db_session.commit()

    response = _data_request(client, token, "deletion")

    assert response.status_code == 200, response.text
    request_id = response.json()["request_id"]
    assert request_id.startswith(f"deletion_{user.id}_")
    assert gdpr_mails["received"] == [("exported.then.erased@example.com", "deletion", request_id)]
    assert gdpr_mails["deletion"] == [("exported.then.erased@example.com", request_id)]


def test_the_export_received_mail_names_the_request_id_the_client_got(client, db_session, gdpr_mails):
    token, _ = _checkout_ready_buyer(client, db_session, email="mailed.export@example.com")

    response = _data_request(client, token, "export")

    request_id = response.json()["request_id"]
    assert gdpr_mails["received"] == [("mailed.export@example.com", "export", request_id)]


# --- export request: a failed publish marks only its own entry ---------------


def _export_entry(request_id, status, requested_at, expires_at=None):
    return {
        "request_id": request_id,
        "requested_at": requested_at.isoformat(),
        "status": status,
        "expires_at": None if expires_at is None else expires_at.isoformat(),
    }


def test_a_build_that_cannot_be_queued_fails_only_the_new_entry(client, db_session, gdpr_mails, monkeypatch):
    token, _ = _checkout_ready_buyer(client, db_session, email="broker.down@example.com")
    now = utc_now()
    old = _export_entry("export_old", "ready", now - timedelta(days=3), now - timedelta(days=2))
    user = db_session.query(User).filter_by(email="broker.down@example.com").one()
    user.data_export_requests = [old]
    db_session.commit()

    def broker_down(*args, **kwargs):
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(tasks.build_gdpr_export, "apply_async", broker_down)

    response = _data_request(client, token, "export")

    assert response.status_code == 503
    db_session.expire_all()
    entries = db_session.query(User).filter_by(email="broker.down@example.com").one().data_export_requests
    assert [e["status"] for e in entries if e["request_id"] == "export_old"] == ["ready"]
    assert [e["status"] for e in entries if e["request_id"] != "export_old"] == ["failed"]


def test_the_build_is_published_without_broker_retries(client, db_session, gdpr_mails, monkeypatch):
    """The client waits for the answer, so a publish must fail fast."""
    token, _ = _checkout_ready_buyer(client, db_session, email="publish.once@example.com")
    published = []
    monkeypatch.setattr(
        tasks.build_gdpr_export, "apply_async",
        lambda args=None, kwargs=None, **options: published.append(options),
    )

    assert _data_request(client, token, "export").status_code == 200

    assert published == [{"retry": False}]


# --- the User-Agent kept in the consent history -----------------------------


def _request(headers):
    return Request({"type": "http", "headers": [(k.encode(), v.encode()) for k, v in headers.items()]})


def test_a_request_without_user_agent_stores_none():
    assert consent_user_agent(_request({})) is None


def test_a_user_agent_is_kept_whole_up_to_the_limit_and_cut_beyond_it():
    short = "Mozilla/5.0 test"
    exactly = "a" * CONSENT_USER_AGENT_MAX
    longer = "b" * (CONSENT_USER_AGENT_MAX + 100)

    assert consent_user_agent(_request({"user-agent": short})) == short
    assert consent_user_agent(_request({"user-agent": exactly})) == exactly
    assert consent_user_agent(_request({"user-agent": longer})) == "b" * CONSENT_USER_AGENT_MAX


# --- export_state at the edges ------------------------------------------------


NOW = datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def test_a_build_is_building_until_the_timeout_and_lost_from_the_moment_it_is_reached():
    just_inside = _export_entry("a", "building", NOW - EXPORT_BUILD_TIMEOUT + timedelta(seconds=1))
    at_timeout = _export_entry("b", "building", NOW - EXPORT_BUILD_TIMEOUT)

    assert export_state(just_inside, NOW) == "building"
    assert export_state(at_timeout, NOW) == "gone"


def test_a_ready_export_is_ready_until_it_expires_and_gone_from_that_moment():
    day = timedelta(days=1)
    before = _export_entry("a", "ready", NOW - day, NOW + timedelta(seconds=1))
    at_expiry = _export_entry("b", "ready", NOW - day, NOW)

    assert export_state(before, NOW) == "ready"
    assert export_state(at_expiry, NOW) == "gone"


# --- export entries are told apart by request id -----------------------------


def test_has_export_request_matches_the_request_id_and_needs_a_status():
    entries = [
        _export_entry("export_other", "building", NOW),
        {"request_id": "export_legacy", "requested_at": NOW.isoformat()},
    ]
    user = User(data_export_requests=entries)

    assert has_export_request(user, "export_other") is True
    assert has_export_request(user, "export_missing") is False
    assert has_export_request(user, "export_legacy") is False


def test_a_status_update_changes_only_the_entry_of_its_request_id(tasks_db, db_session):
    user = _create_user(db_session, "two.entries@example.com", [
        _export_entry("export_first", "building", utc_now()),
        _export_entry("export_second", "building", utc_now()),
    ])
    expires = utc_now() + timedelta(hours=24)

    with tasks.task_session() as db:
        assert update_export_status(db, user.id, "export_second", "ready", expires) == "ready"

    db_session.expire_all()
    entries = {e["request_id"]: e for e in db_session.get(User, user.id).data_export_requests}
    assert (entries["export_first"]["status"], entries["export_first"]["expires_at"]) == ("building", None)
    assert entries["export_second"]["status"] == "ready"
    assert entries["export_second"]["expires_at"] == expires.isoformat()


# --- the archive's values ----------------------------------------------------


def test_the_archive_holds_dates_as_iso_strings_and_decimals_as_their_text(
    tasks_db, db_session, tmp_path, monkeypatch
):
    monkeypatch.setattr(settings, "GDPR_EXPORT_DIR", tmp_path / "exports")
    request_id = "export_" + "5" * 32
    user = _create_user(db_session, "values@example.com", [_export_entry(request_id, "building", utc_now())])
    address = Address(user_id=user.id, street="1 Main St", city="Metropolis", state="NY",
                      postal_code="10001", country="US")
    db_session.add(address)
    db_session.commit()
    order = Order(user_id=user.id, shipping_address_id=address.id, total_amount=Decimal("59.97"),
                  currency="USD", status="delivered", payment_status="paid")
    db_session.add(order)
    db_session.commit()
    db_session.refresh(user)
    db_session.refresh(order)

    assert tasks.build_gdpr_export(user.id, request_id) == "ready"

    with zipfile.ZipFile(export_path(request_id)) as zf:
        account = json.loads(zf.read("account.json"))
        stored_order = json.loads(zf.read("orders.json"))[0]
    assert account["created_at"] == user.created_at.isoformat()
    assert "T" in account["created_at"]
    assert stored_order["total_amount"] == str(order.total_amount)
    assert stored_order["created_at"] == order.created_at.isoformat()
    # The column is Numeric: a Decimal text, not a float and not "None".
    assert Decimal(stored_order["total_amount"]) == Decimal("59.97")


# --- clearing out old archives ------------------------------------------------


def _file_aged(directory: Path, name: str, now: datetime, age_seconds: int) -> Path:
    path = directory / name
    path.write_bytes(b"x")
    mtime_ns = int((now.timestamp() - age_seconds) * 1_000_000_000)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path


def test_the_archive_holds_the_address_and_names_each_order_was_placed_with(
    client, db_session, gdpr_mails, export_builds, tasks_db
):
    token, order, product, _ = _place(client, db_session, email="moved@example.com")
    placed_name = product.name
    changed = client.patch(
        f"{USERS_PREFIX}/addresses/{order['shipping_address']['id']}",
        json={"street": "99 New Street"},
        headers=_auth_headers(token),
    )
    assert changed.status_code == 200, changed.text
    product.name = "Renamed product"
    db_session.commit()

    request_id = _data_request(client, token, "export").json()["request_id"]
    user_id = db_session.query(User).filter_by(email="moved@example.com").one().id
    assert tasks.build_gdpr_export.run(user_id, request_id) == "ready"

    with zipfile.ZipFile(export_path(request_id)) as zf:
        stored = json.loads(zf.read("orders.json"))[0]
    assert stored["ship_to_street"] == "123 Main Street"
    assert (stored["ship_to_city"], stored["ship_to_postal_code"], stored["ship_to_country"]) == (
        "Springfield", "62701", "US"
    )
    assert stored["items"][0]["product_name_snapshot"] == placed_name


def test_anonymisation_deletes_the_account_s_cart_and_no_other(
    client, db_session, gdpr_mails, tasks_db, fake_redis
):
    token, _, product, _ = _place(client, db_session, email="cart.erased@example.com")
    other_token, _, other_product, _ = _place(client, db_session, email="cart.kept@example.com")
    for owner, item in ((token, product), (other_token, other_product)):
        added = client.post(f"{CART_PREFIX}/items", json={"product_id": item.id, "quantity": 1},
                            headers=_auth_headers(owner))
        assert added.status_code == 200, added.text
    assert _data_request(client, token, "deletion").status_code == 200
    db_session.expire_all()
    erased = db_session.query(User).filter_by(email="cart.erased@example.com").one()
    kept = db_session.query(User).filter_by(email="cart.kept@example.com").one()
    erased.data_deletion_date = utc_now() - timedelta(days=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1)
    db_session.commit()
    assert fake_redis.exists(f"cart:{erased.id}")

    assert tasks.cleanup_inactive_accounts.run() == 1

    assert not fake_redis.exists(f"cart:{erased.id}")
    assert fake_redis.exists(f"cart:{kept.id}")


def test_archives_are_deleted_only_once_older_than_their_limit_and_all_of_them_are_counted(
    tmp_path, monkeypatch
):
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    monkeypatch.setattr(settings, "GDPR_EXPORT_DIR", export_dir)
    monkeypatch.setattr(settings, "GDPR_EXPORT_EXPIRY_HOURS", 24)
    limit = 24 * 3600

    expired_a = _file_aged(export_dir, "expired_a.zip", NOW, limit + 1)
    expired_b = _file_aged(export_dir, "expired_b.zip", NOW, limit + 1)
    at_limit = _file_aged(export_dir, "at_limit.zip", NOW, limit)
    stale_tmp = _file_aged(export_dir, "stale.zip.tmp", NOW, 3601)
    tmp_at_limit = _file_aged(export_dir, "building.zip.tmp", NOW, 3600)

    assert delete_expired_exports(NOW) == 3

    assert not (expired_a.exists() or expired_b.exists() or stale_tmp.exists())
    assert at_limit.exists() and tmp_at_limit.exists()
