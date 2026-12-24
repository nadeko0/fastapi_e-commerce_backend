from datetime import UTC, datetime, timedelta

import pytest
from freezegun import freeze_time
from hypothesis import HealthCheck, given
from hypothesis import settings as settings_hypothesis
from hypothesis import strategies as st
from sqlalchemy import event

from app import tasks
from app.core.clock import utc_now
from app.core.config import settings
from app.core.security import get_password_hash, verify_password
from app.models.address import Address
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_ledger import PaymentDispute
from app.models.user import User
from app.schemas.order import OrderStatus, PaymentStatus
from app.tasks import cleanup_inactive_accounts, purge_expired_deletion_requests


def _make_deletion_requested_user(db_session, email, days_since_request):
    user = User(
        email=email,
        hashed_password=get_password_hash("Str0ngPass1"),
        gdpr_consent=True,
        privacy_policy_accepted=True,
        is_active=False,
        data_deletion_requested=True,
        data_deletion_date=utc_now() - timedelta(days=days_since_request),
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def test_purge_anonymizes_accounts_past_grace_period(db_session):
    # Regression test: the purge used to wait two years (a separate
    # inactivity setting, since removed) even though the deletion endpoints
    # tell users their account "will be permanently deleted within 24
    # hours". purge_expired_deletion_requests (extracted from the Celery
    # task) must use DATA_DELETION_GRACE_PERIOD_DAYS.
    expired = _make_deletion_requested_user(
        db_session, "expired@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    original_id = expired.id

    purged_count = purge_expired_deletion_requests(db_session)

    assert purged_count == 1
    # Regression test: the User row (and its cascade="all, delete-orphan"
    # orders/order items) used to be hard-deleted outright, which would
    # also wipe the account's order/invoice history. Most EU member states
    # require invoices retained ~10 years for tax purposes (GDPR Art.
    # 17(3)(b) exempts data still needed for a legal obligation), so the
    # row must survive with its personal identifiers scrubbed instead.
    scrubbed = db_session.query(User).filter(User.id == original_id).first()
    assert scrubbed is not None
    assert scrubbed.email == f"deleted-user-{original_id}@deleted.invalid"
    assert scrubbed.full_name is None
    assert scrubbed.phone is None


def test_purge_leaves_accounts_within_grace_period(db_session):
    within_grace = _make_deletion_requested_user(
        db_session, "recent@example.com", days_since_request=0,
    )

    purged_count = purge_expired_deletion_requests(db_session)

    assert purged_count == 0
    assert db_session.query(User).filter(User.id == within_grace.id).first() is not None


def test_purge_scrubs_addresses_without_an_n_plus_1_query_per_account(db_session):
    """Regression test: `for address in account.addresses` inside the purge
    loop used to lazy-load each account's addresses with a separate SELECT
    per account (classic N+1) - fine for one test account, not fine for a
    daily sweep over a real accounts table. purge_expired_deletion_requests
    now eager-loads addresses via selectinload(User.addresses), so the
    number of SELECTs stays flat (one extra query total) as the number of
    matched accounts grows."""
    accounts = [
        _make_deletion_requested_user(
            db_session, f"expired{i}@example.com",
            days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
        )
        for i in range(5)
    ]
    for account in accounts:
        address = Address(
            user_id=account.id,
            street="123 Main Street",
            city="Springfield",
            state="Illinois",
            postal_code="62701",
            country="US",
            is_default=True,
        )
        db_session.add(address)
    db_session.commit()

    queries = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        if statement.strip().upper().startswith("SELECT"):
            queries.append(statement)

    event.listen(db_session.bind, "before_cursor_execute", _count)
    try:
        purged_count = purge_expired_deletion_requests(db_session)
    finally:
        event.remove(db_session.bind, "before_cursor_execute", _count)

    assert purged_count == 5
    # One SELECT for the accounts query, one for the eager-loaded addresses
    # (selectinload issues a single second query, not one per account) -
    # strictly less than one-per-account (5), which is what an N+1 would
    # produce.
    # The account batch and its addresses, the events, and the order snapshots to scrub.
    assert len(queries) <= 4, queries
    for account in accounts:
        scrubbed_address = (
            db_session.query(Address).filter(Address.user_id == account.id).first()
        )
        assert scrubbed_address.street == "REDACTED"


def test_purge_scrubs_every_trace_of_the_person(db_session):
    """Regression test (F-07): the purge skipped addresses the user had
    already deleted (soft delete, is_active=False), which kept their street,
    city and postal code, and never touched consent_history (the IP address
    and user agent of every consent given) or data_export_requests."""
    account = _make_deletion_requested_user(
        db_session, "gone@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    account.consent_history = [
        {"type": "gdpr", "granted": True, "timestamp": "2026-01-01T00:00:00",
         "ip_address": "203.0.113.7", "user_agent": "Mozilla/5.0 (Gone)"},
        {"type": "marketing", "granted": False, "timestamp": "2026-02-01T00:00:00",
         "ip_address": "198.51.100.9", "user_agent": "curl/8.0"},
    ]
    account.data_export_requests = [
        {"request_id": "export_1", "requested_at": "2026-03-01T00:00:00",
         "ip_address": "203.0.113.7"},
    ]
    # Different countries only because the test database is SQLite, where
    # uix_active_user_address is a plain unique index: on Postgres it is
    # partial (WHERE is_active), and two scrubbed, inactive addresses in the
    # same country do not collide.
    for street, country, is_active in (
        ("Old Street 5", "DE", False),
        ("New Street 7", "US", True),
    ):
        db_session.add(Address(
            user_id=account.id, street=street, city="Town", state="ST",
            postal_code="99999", country=country, is_active=is_active,
            delivery_phone="+15550000000", delivery_instructions="Ring twice",
        ))
    db_session.commit()

    assert purge_expired_deletion_requests(db_session) == 1

    db_session.expire_all()
    addresses = db_session.query(Address).filter(Address.user_id == account.id).all()
    assert len(addresses) == 2
    for address in addresses:
        assert (address.street, address.city, address.state, address.postal_code) == (
            "REDACTED", "REDACTED", "REDACTED", "REDACTED"
        )
        assert address.delivery_phone is None
        assert address.delivery_instructions is None
        assert address.is_active is False
    # Country stays: it is what tax records of past orders need.
    assert {a.country for a in addresses} == {"DE", "US"}

    scrubbed = db_session.get(User, account.id)
    # Art. 7(1): the fact, type and time of each consent stay as evidence;
    # who gave it (network address, browser) does not.
    assert scrubbed.consent_history == [
        {"type": "gdpr", "granted": True, "timestamp": "2026-01-01T00:00:00",
         "ip_address": None, "user_agent": None},
        {"type": "marketing", "granted": False, "timestamp": "2026-02-01T00:00:00",
         "ip_address": None, "user_agent": None},
    ]
    assert scrubbed.data_export_requests == []


def _expired(db_session, count):
    return [
        _make_deletion_requested_user(
            db_session, f"expired{i}@example.com",
            days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
        )
        for i in range(count)
    ]


def test_purge_does_not_reprocess_already_anonymised_accounts(db_session, monkeypatch):
    """Regression test (F-37): nothing in the selection excluded accounts a
    previous run had already anonymised, so every daily run re-scrubbed - and
    re-hashed a password for - every account erased since the service went
    live. The work grew without bound until a run no longer fit the soft
    time limit and rolled back, every day, silently."""
    _expired(db_session, 3)
    assert purge_expired_deletion_requests(db_session) == 3

    hashed = []
    monkeypatch.setattr(
        "app.tasks.get_password_hash", lambda password: hashed.append(1) or "x"
    )

    assert purge_expired_deletion_requests(db_session) == 0
    assert hashed == []


def test_purge_picks_up_only_new_requests_on_the_next_run(db_session):
    _expired(db_session, 2)
    purge_expired_deletion_requests(db_session)
    newcomer = _make_deletion_requested_user(
        db_session, "newcomer@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )

    assert purge_expired_deletion_requests(db_session) == 1
    db_session.expire_all()
    assert db_session.get(User, newcomer.id).email == (
        f"deleted-user-{newcomer.id}@deleted.invalid"
    )


def test_purge_commits_each_batch_so_a_failure_keeps_earlier_batches(
    db_session, monkeypatch
):
    """With one commit at the very end, a run interrupted part-way (the task's
    soft time limit, a lost connection) rolled back everything it had done.
    Batches commit as they finish: an interruption keeps the earlier ones,
    and the next run carries on from there."""
    from celery.exceptions import SoftTimeLimitExceeded

    accounts = _expired(db_session, 5)
    calls = []

    def hash_until_the_time_limit(password):
        calls.append(1)
        if len(calls) == 2:
            raise SoftTimeLimitExceeded()
        return "hashed"

    monkeypatch.setattr("app.tasks.get_password_hash", hash_until_the_time_limit)

    try:
        purge_expired_deletion_requests(db_session, batch_size=2)
    except SoftTimeLimitExceeded:
        db_session.rollback()
    else:
        raise AssertionError("the interruption should propagate")

    db_session.expire_all()
    emails = [db_session.get(User, a.id).email for a in accounts]
    assert emails[:2] == [f"deleted-user-{a.id}@deleted.invalid" for a in accounts[:2]]
    assert emails[2:] == [f"expired{i}@example.com" for i in range(2, 5)]

    monkeypatch.setattr("app.tasks.get_password_hash", lambda password: "hashed")
    assert purge_expired_deletion_requests(db_session, batch_size=2) == 3


def test_purge_processes_every_batch(db_session, monkeypatch):
    accounts = _expired(db_session, 5)
    commits = []
    real_commit = db_session.commit
    monkeypatch.setattr(db_session, "commit", lambda: commits.append(1) or real_commit())

    assert purge_expired_deletion_requests(db_session, batch_size=2) == 5

    assert len(commits) == 3  # 2 + 2 + 1
    db_session.expire_all()
    for account in accounts:
        assert db_session.get(User, account.id).email.endswith("@deleted.invalid")


PURGE_NOW = datetime(2026, 10, 20, 3, 0, 0, tzinfo=UTC)


def _requested_at(db_session, email, requested_at, **overrides):
    fields = {
        "email": email, "hashed_password": "x", "gdpr_consent": True,
        "privacy_policy_accepted": True, "is_active": False,
        "data_deletion_requested": True, "data_deletion_date": requested_at,
        **overrides,
    }
    user = User(**fields)
    db_session.add(user)
    db_session.commit()
    return user


def test_purge_grace_period_boundary_is_inclusive(db_session):
    grace = timedelta(days=settings.DATA_DELETION_GRACE_PERIOD_DAYS)
    due = _requested_at(db_session, "due@example.com", PURGE_NOW - grace)
    early = _requested_at(
        db_session, "early@example.com", PURGE_NOW - grace + timedelta(seconds=1)
    )

    with freeze_time(PURGE_NOW):
        assert purge_expired_deletion_requests(db_session) == 1

    db_session.expire_all()
    assert db_session.get(User, due.id).email.endswith("@deleted.invalid")
    assert db_session.get(User, early.id).email == "early@example.com"

    # One second later the second request is due as well, and only it.
    with freeze_time(PURGE_NOW + timedelta(seconds=1)):
        assert purge_expired_deletion_requests(db_session) == 1
    db_session.expire_all()
    assert db_session.get(User, early.id).email.endswith("@deleted.invalid")


@settings_hypothesis(max_examples=40, deadline=None,
                     suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(seconds_ago=st.integers(min_value=-86_400, max_value=3 * 86_400))
def test_purge_takes_a_request_exactly_when_its_grace_period_is_over(db_session, seconds_ago):
    """Any request age: purged on this run iff at least the grace period has
    passed. Accounts left from earlier examples are either already
    anonymised (skipped, F-37) or still in their grace period at this same
    frozen instant, so each run counts only the new account."""
    grace_seconds = settings.DATA_DELETION_GRACE_PERIOD_DAYS * 86_400
    user = _requested_at(
        db_session, f"u{db_session.query(User).count()}@example.com",
        PURGE_NOW - timedelta(seconds=seconds_ago),
    )

    with freeze_time(PURGE_NOW):
        purged = purge_expired_deletion_requests(db_session)

    assert purged == (1 if seconds_ago >= grace_seconds else 0)
    db_session.expire_all()
    assert db_session.get(User, user.id).email.endswith("@deleted.invalid") is bool(purged)


@pytest.mark.parametrize(
    "overrides",
    [
        # Deletion requested, but the account was reactivated since.
        {"is_active": True},
        # Merely inactive, no erasure request: not this sweep's business.
        {"data_deletion_requested": False},
        # Flag set without a date: never treated as due.
        {"data_deletion_date": None},
    ],
)
def test_purge_needs_an_inactive_account_with_a_dated_request(db_session, overrides):
    user = _requested_at(
        db_session, "keep@example.com", PURGE_NOW - timedelta(days=365), **overrides
    )

    with freeze_time(PURGE_NOW):
        assert purge_expired_deletion_requests(db_session) == 0

    db_session.expire_all()
    assert db_session.get(User, user.id).email == "keep@example.com"


def test_purged_account_can_no_longer_log_in(client, db_session):
    _make_deletion_requested_user(
        db_session, "former@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    purge_expired_deletion_requests(db_session)

    for username in ("former@example.com", "deleted-user-1@deleted.invalid"):
        response = client.post(
            "/api/v1/users/login", data={"username": username, "password": "Str0ngPass1"}
        )
        assert response.status_code in (400, 401), (username, response.text)


def test_cleanup_inactive_accounts_task_runs_the_purge_in_its_own_session(
    db_session, tasks_db
):
    _make_deletion_requested_user(
        db_session, "task@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )

    assert cleanup_inactive_accounts() == 1
    assert cleanup_inactive_accounts() == 0


def test_purge_ignores_active_accounts(db_session):
    # An active user has no deletion request at all - never eligible.
    active = User(
        email="active@example.com",
        hashed_password=get_password_hash("Str0ngPass1"),
        gdpr_consent=True,
        privacy_policy_accepted=True,
        is_active=True,
    )
    db_session.add(active)
    db_session.commit()
    db_session.refresh(active)

    purged_count = purge_expired_deletion_requests(db_session)

    assert purged_count == 0
    assert db_session.query(User).filter(User.id == active.id).first() is not None


def test_order_in_fulfilment_keeps_snapshot_and_loses_it_when_finished(db_session):
    from app.models.order import Order
    from app.schemas.order import OrderStatus, PaymentStatus

    user = _make_deletion_requested_user(
        db_session, "fulfil@example.com", days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1
    )
    address = Address(
        user_id=user.id, street="42 Port St", city="Port", state="CA",
        postal_code="90001", country="US", is_active=True, address_type="home",
    )
    db_session.add(address)
    db_session.commit()

    order = Order(
        user_id=user.id, shipping_address_id=address.id, total_amount=100,
        currency="USD", status=OrderStatus.PROCESSING, payment_status=PaymentStatus.PAID,
        ship_to_street="42 Port St", ship_to_city="Port", ship_to_state="CA",
        ship_to_postal_code="90001", ship_to_country="US", ship_to_address_type="home",
    )
    db_session.add(order)
    db_session.commit()

    assert purge_expired_deletion_requests(db_session) == 1
    db_session.expire_all()
    reloaded_order = db_session.get(Order, order.id)
    assert reloaded_order.ship_to_street == "42 Port St"
    reloaded_user = db_session.get(User, user.id)
    assert reloaded_user.email.startswith("deleted-user-")

    reloaded_order.status = OrderStatus.DELIVERED
    db_session.commit()
    purge_expired_deletion_requests(db_session)
    db_session.expire_all()
    assert db_session.get(Order, order.id).ship_to_street == "REDACTED"


def test_order_with_open_dispute_preserves_snapshot_until_closed(db_session):
    from app.models.order import Order
    from app.models.payment import Payment
    from app.models.payment_ledger import PaymentDispute
    from app.schemas.order import OrderStatus, PaymentStatus

    user = _make_deletion_requested_user(
        db_session, "dispute@example.com", days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1
    )
    address = Address(
        user_id=user.id, street="10 Claim Way", city="Town", state="NY",
        postal_code="10001", country="US", is_active=True, address_type="home",
    )
    db_session.add(address)
    db_session.commit()

    order = Order(
        user_id=user.id, shipping_address_id=address.id, total_amount=50,
        currency="USD", status=OrderStatus.DELIVERED, payment_status=PaymentStatus.PAID,
        ship_to_street="10 Claim Way", ship_to_city="Town", ship_to_state="NY",
        ship_to_postal_code="10001", ship_to_country="US", ship_to_address_type="home",
    )
    db_session.add(order)
    db_session.commit()

    payment = Payment(order_id=order.id, amount=5000, currency="usd", status="succeeded", payment_intent_id="pi_disp")
    db_session.add(payment)
    db_session.commit()

    dispute = PaymentDispute(payment_id=payment.id, dispute_id="dp_test", amount=5000, currency="usd", status="needs_response")
    db_session.add(dispute)
    db_session.commit()

    purge_expired_deletion_requests(db_session)
    db_session.expire_all()
    assert db_session.get(Order, order.id).ship_to_street == "10 Claim Way"

    dispute.status = "won"
    db_session.commit()
    purge_expired_deletion_requests(db_session)
    db_session.expire_all()
    assert db_session.get(Order, order.id).ship_to_street == "REDACTED"


def test_unfinished_order_snapshot_scrubbed_after_30_day_cap(db_session):
    from app.models.order import Order
    from app.schemas.order import OrderStatus, PaymentStatus

    user = _make_deletion_requested_user(
        db_session, "stale@example.com", days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1
    )
    address = Address(
        user_id=user.id, street="5 Old Rd", city="Oldville", state="TX",
        postal_code="75001", country="US", is_active=True, address_type="home",
    )
    db_session.add(address)
    db_session.commit()

    order = Order(
        user_id=user.id, shipping_address_id=address.id, total_amount=20,
        currency="USD", status=OrderStatus.PROCESSING, payment_status=PaymentStatus.PAID,
        ship_to_street="5 Old Rd", ship_to_city="Oldville", ship_to_state="TX",
        ship_to_postal_code="75001", ship_to_country="US", ship_to_address_type="home",
        created_at=utc_now() - timedelta(days=31),
    )
    db_session.add(order)
    db_session.commit()

    purge_expired_deletion_requests(db_session)
    db_session.expire_all()
    assert db_session.get(Order, order.id).ship_to_street == "REDACTED"


def test_is_anonymised_email_filters_dummy_addresses():
    from app.services.orders import is_anonymised_email

    assert is_anonymised_email("deleted-user-123@deleted.invalid") is True
    # A customer may really be called that; only the reserved domain counts.
    assert is_anonymised_email("deleted-user-999@example.com") is False
    assert is_anonymised_email("alice@deleted.invalid") is True
    assert is_anonymised_email("normal@example.com") is False
    assert is_anonymised_email(None) is False


def _make_order_for_user(
    db_session,
    user,
    *,
    status=OrderStatus.DELIVERED,
    created_at=None,
    street="10 Claim Way",
    delivery_phone=None,
    delivery_instructions=None,
):
    address = Address(
        user_id=user.id,
        street=street,
        city="Town",
        state="NY",
        postal_code="10001",
        country="US",
        is_active=True,
        address_type="home",
    )
    db_session.add(address)
    db_session.commit()

    order = Order(
        user_id=user.id,
        shipping_address_id=address.id,
        total_amount=50,
        currency="USD",
        status=status,
        payment_status=PaymentStatus.PAID,
        ship_to_name="Erased Buyer",
        ship_to_phone="+15550001111",
        ship_to_street=street,
        ship_to_city="Town",
        ship_to_state="NY",
        ship_to_postal_code="10001",
        ship_to_country="US",
        ship_to_address_type="home",
        ship_to_delivery_phone=delivery_phone,
        ship_to_delivery_instructions=delivery_instructions,
        **({"created_at": created_at} if created_at is not None else {}),
    )
    db_session.add(order)
    db_session.commit()
    return order


def test_purge_clears_marketing_consent_and_sets_unusable_random_password(db_session):
    account = _make_deletion_requested_user(
        db_session,
        "consent@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    account.marketing_consent = True
    db_session.commit()

    assert purge_expired_deletion_requests(db_session) == 1

    db_session.expire_all()
    scrubbed = db_session.get(User, account.id)
    assert scrubbed.marketing_consent is False
    assert not verify_password("None", scrubbed.hashed_password)


def test_purge_emails_retained_record_categories_in_completion_notice(db_session, monkeypatch):
    outbox = []

    class DummyEmailProvider:
        def send(self, to_email, subject, html_content):
            outbox.append((to_email, subject, html_content))
            return True

    monkeypatch.setattr("app.services.email.get_email_provider", DummyEmailProvider)
    _make_deletion_requested_user(
        db_session,
        "notice@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )

    assert purge_expired_deletion_requests(db_session) == 1
    assert len(outbox) == 1
    to_email, _, html_content = outbox[0]
    assert to_email == "notice@example.com"
    assert "Accounting and invoice records required by statutory retention obligations" in html_content
    assert "Name, phone and shipping address on active orders or orders with an open dispute" in html_content


def test_open_dispute_on_one_order_does_not_block_scrubbing_other_orders(db_session):
    disputed_user = _make_deletion_requested_user(
        db_session,
        "disputed-owner@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    clear_user = _make_deletion_requested_user(
        db_session,
        "clear-owner@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    disputed_order = _make_order_for_user(db_session, disputed_user, street="1 Dispute Rd")
    clear_order = _make_order_for_user(db_session, clear_user, street="2 Clear Rd")
    payment = Payment(
        order_id=disputed_order.id,
        amount=5000,
        currency="usd",
        status="succeeded",
        payment_intent_id="pi_disp_isolated",
    )
    db_session.add(payment)
    db_session.commit()
    db_session.add(
        PaymentDispute(
            payment_id=payment.id,
            dispute_id="dp_isolated",
            amount=5000,
            currency="usd",
            status="needs_response",
        )
    )
    db_session.commit()

    purge_expired_deletion_requests(db_session)

    db_session.expire_all()
    assert db_session.get(Order, disputed_order.id).ship_to_street == "1 Dispute Rd"
    assert db_session.get(Order, clear_order.id).ship_to_street == "REDACTED"


def test_scrub_leaves_non_erased_customers_delivered_orders_untouched(db_session):
    active_user = User(
        email="still-here@example.com",
        hashed_password=get_password_hash("Str0ngPass1"),
        gdpr_consent=True,
        privacy_policy_accepted=True,
        is_active=True,
    )
    db_session.add(active_user)
    db_session.commit()
    active_order = _make_order_for_user(
        db_session, active_user, street="77 Active Ave", delivery_phone="+15559990000"
    )
    erased_user = _make_deletion_requested_user(
        db_session,
        "erased-order-owner@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    erased_order = _make_order_for_user(db_session, erased_user, street="88 Erased Rd")

    purge_expired_deletion_requests(db_session)

    db_session.expire_all()
    reloaded_active = db_session.get(Order, active_order.id)
    assert reloaded_active.ship_to_street == "77 Active Ave"
    assert reloaded_active.ship_to_delivery_phone == "+15559990000"
    assert db_session.get(Order, erased_order.id).ship_to_street == "REDACTED"


def test_the_recipient_of_an_erased_account_stays_only_on_an_order_still_to_be_delivered(db_session):
    delivered, paid = (
        _make_order_for_user(
            db_session,
            _make_deletion_requested_user(
                db_session,
                f"{status.value}@example.com",
                days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
            ),
            status=status,
        )
        for status in (OrderStatus.DELIVERED, OrderStatus.CONFIRMED)
    )

    assert purge_expired_deletion_requests(db_session) == 2

    db_session.expire_all()
    delivered, paid = db_session.get(Order, delivered.id), db_session.get(Order, paid.id)
    assert (delivered.ship_to_name, delivered.ship_to_phone) == (None, None)
    assert (paid.ship_to_name, paid.ship_to_phone) == ("Erased Buyer", "+15550001111")


def test_scrub_clears_delivery_phone_and_instructions(db_session):
    user = _make_deletion_requested_user(
        db_session,
        "delivery-pii@example.com",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    order = _make_order_for_user(
        db_session,
        user,
        delivery_phone="+15551234567",
        delivery_instructions="Leave at side gate",
    )

    purge_expired_deletion_requests(db_session)

    db_session.expire_all()
    reloaded = db_session.get(Order, order.id)
    assert reloaded.ship_to_delivery_phone is None
    assert reloaded.ship_to_delivery_instructions is None


def test_unfinished_order_snapshot_scrubbed_at_exact_30_day_boundary(db_session):
    with freeze_time(PURGE_NOW):
        user = _make_deletion_requested_user(
            db_session,
            "boundary30@example.com",
            days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
        )
        order = _make_order_for_user(
            db_session,
            user,
            status=OrderStatus.PROCESSING,
            created_at=PURGE_NOW - timedelta(days=tasks.ORDER_SNAPSHOT_MAX_HOLD_DAYS),
        )
        purge_expired_deletion_requests(db_session)

    db_session.expire_all()
    assert db_session.get(Order, order.id).ship_to_street == "REDACTED"


def test_scrub_is_idempotent_and_returns_total_count_across_batches(db_session):
    user = _make_deletion_requested_user(
        db_session,
        "deleted-user-batch@deleted.invalid",
        days_since_request=settings.DATA_DELETION_GRACE_PERIOD_DAYS + 1,
    )
    orders = [_make_order_for_user(db_session, user, street=f"{i} Batch St") for i in range(3)]

    with freeze_time(PURGE_NOW):
        assert tasks._scrub_retained_order_snapshots(db_session, batch_size=2) == 3

    db_session.expire_all()
    first_updated_at = {o.id: db_session.get(Order, o.id).updated_at for o in orders}

    with freeze_time(PURGE_NOW + timedelta(minutes=5)):
        assert tasks._scrub_retained_order_snapshots(db_session, batch_size=2) == 0

    db_session.expire_all()
    for order in orders:
        assert db_session.get(Order, order.id).updated_at == first_updated_at[order.id]
