"""Row locks that only a real PostgreSQL server can show.

Locks that the rest of the suite cannot observe on SQLite, among them:

* a replay of a failed Stripe event locks its row, so two admins cannot both
  publish it;
* the expiry sweep skips, rather than waits for, an order another connection
  is working on (``FOR UPDATE SKIP LOCKED`` in app/tasks.py);
* an export request locks the user row while it decides whether to start a
  build, so a second request waits and then answers the first one's export;
* a failed export publish re-reads the export row under a row lock, so a
  concurrent change of that row is waited for, not overwritten by stale data.

Every test names, next to it, the mutants it is written to kill.  Like
tests/integration/test_postgres_only.py, these are skipped unless
TEST_DATABASE_URL points at a server (see tests/conftest.py).
"""
import contextlib
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal

from conftest import TestingSessionLocal, async_engine, engine, requires_postgres
from fastapi.testclient import TestClient
from payment_support import Shop
from sqlalchemy import event, text

from app import tasks
from app.api.v1.admin import webhook_events
from app.core.clock import utc_now
from app.core.config import settings
from app.main import app
from app.models.order import Order
from app.models.payment import Payment, WebhookEvent
from app.models.user import User

pytestmark = requires_postgres

LEGAL = "/api/v1/legal"


def test_two_replays_of_one_failed_event_publish_it_once(client, db_session, monkeypatch):
    # Kills: the FOR UPDATE of replay_webhook_event removed.
    db_session.add(WebhookEvent(event_id="evt_replay_race", event_type="payment_intent.succeeded",
                                payload='{"id": "evt_replay_race"}', status="failed", attempts=5))
    db_session.commit()
    published = []
    monkeypatch.setattr(webhook_events, "enqueue_event", lambda event_id: published.append(event_id) or True)
    shop = Shop(client, db_session)
    admins = [shop.admin(), shop.admin()]
    both_read = threading.Barrier(2)

    def hold(conn, cursor, statement, *rest):
        # Without the lock both requests read the row before either changes
        # it; with it the second cannot read, and the first stops waiting.
        if statement.startswith("SELECT") and "FROM webhook_events" in statement:
            with contextlib.suppress(threading.BrokenBarrierError):
                both_read.wait(timeout=2)

    def replay(headers):
        with TestClient(app) as own_client:
            return own_client.post("/api/v1/admin/webhook-events/evt_replay_race/replay", headers=headers)

    event.listen(async_engine.sync_engine, "after_cursor_execute", hold)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = sorted(response.status_code for response in pool.map(replay, admins))
    finally:
        event.remove(async_engine.sync_engine, "after_cursor_execute", hold)

    assert codes == [200, 409]
    assert published == ["evt_replay_race"]


def _blocked_on_a_lock():
    """How many backends are waiting for a lock right now."""
    with engine.connect() as connection:
        return connection.execute(text(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )).scalar_one()


def _wait_until(condition, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _age_past_the_expiry_window(db_session, order_id):
    order = db_session.get(Order, order_id)
    order.created_at = utc_now() - timedelta(minutes=settings.UNPAID_ORDER_EXPIRE_MINUTES + 1)
    db_session.commit()


def _attach_an_abandoned_attempt(db_session, order):
    """An open attempt too old to still be paid (CHECKOUT_SESSION_EXPIRE_MINUTES
    has passed, so has_unclosable_payment_attempt is false), yet open_payment_attempts
    still returns it: the sweep closes it and then reads the order row a second
    time under FOR UPDATE. A "pending-" intent is one that never reached the
    provider, so closing it asks the provider nothing."""
    db_session.add(Payment(
        order_id=order["id"],
        payment_intent_id=f"pending-{uuid.uuid4().hex}",
        amount=int(Decimal(str(order["total_amount"])) * 100),
        currency=order["currency"],
        status="processing",
        created_at=utc_now() - timedelta(minutes=settings.CHECKOUT_SESSION_EXPIRE_MINUTES + 1),
    ))
    db_session.commit()


# -- The expiry sweep's SKIP LOCKED ------------------------------------------

def test_the_expiry_sweep_does_not_wait_for_an_order_a_request_holds(
    client, db_session, monkeypatch
):
    # Kills two mutants of app/tasks.py expire_unpaid_orders, the second
    # SELECT of the row:
    #   select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
    # -> with_for_update(skip_locked=None), and -> with_for_update(skip_locked=False).
    #
    # A request takes the row of an expired order, as /pay does while it talks
    # to Stripe. The sweep must finish without waiting for it, leave that
    # order untouched and still cancel the expired order nobody holds.
    # The order has an open attempt old enough that it can no longer be paid:
    # the sweep closes it, rolls back the row lock it took first, and reads
    # the row again with FOR UPDATE - the SELECT these mutants change. The
    # request takes its lock once that first lock is released (the gate
    # below), so the second SELECT meets it: skip_locked None/False waits
    # for the request and the sweep is still running while the request holds
    # the row, then cancels the order once the request commits.
    monkeypatch.setattr("app.api.v1.orders.create.send_order_received_email", lambda *a, **k: True)
    monkeypatch.setattr(tasks, "send_order_cancellation_email", lambda *a, **k: True)
    shop = Shop(client, db_session)
    product = shop.product(stock=10)
    held_order = shop.order_of(shop.buyer(), product, quantity=2)
    free_order = shop.order_of(shop.buyer(), product, quantity=1)
    _age_past_the_expiry_window(db_session, held_order["id"])
    _age_past_the_expiry_window(db_session, free_order["id"])
    _attach_an_abandoned_attempt(db_session, held_order)

    real_close_attempts_at_provider = tasks.close_attempts_at_provider
    holder_may_take_the_row = threading.Event()
    holder_has_the_row = threading.Event()

    def close_after_the_first_lock_is_released(provider, attempts_to_close):
        # Runs after the sweep's db.rollback() of its first read of the
        # order: the row is free, so this thread can take it and the sweep's
        # second SELECT has to meet the lock.
        holder_may_take_the_row.set()
        holder_has_the_row.wait(timeout=15)
        return real_close_attempts_at_provider(provider, attempts_to_close)

    monkeypatch.setattr(
        tasks, "close_attempts_at_provider", close_after_the_first_lock_is_released
    )

    sweep_db = TestingSessionLocal()
    result = {}
    done = threading.Event()

    def sweep():
        try:
            result["cancelled"] = tasks.expire_unpaid_orders(sweep_db)
        finally:
            sweep_db.close()
            done.set()

    thread = threading.Thread(target=sweep)
    holder = None
    waited_for_lock = False
    try:
        thread.start()
        assert holder_may_take_the_row.wait(timeout=15), (
            "the expiry sweep never reached the attempt of the order it locked"
        )
        holder = TestingSessionLocal()
        holder.execute(
            text("SELECT id FROM orders WHERE id = :id FOR UPDATE"), {"id": held_order["id"]}
        ).scalar_one()
        holder_has_the_row.set()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not done.is_set():
            if _blocked_on_a_lock() >= 1:
                waited_for_lock = True
                break
            time.sleep(0.02)
        finished_while_locked = done.is_set()
    finally:
        holder_has_the_row.set()
        if holder is not None:
            holder.commit()
            holder.close()
        thread.join(timeout=30)

    assert not waited_for_lock, (
        "expire_unpaid_orders waited for an order another connection held: "
        "SKIP LOCKED must skip the locked row, not block on it"
    )
    assert finished_while_locked, (
        "expire_unpaid_orders did not finish while another connection held one expired order"
    )
    assert not thread.is_alive()
    assert result["cancelled"] == 1
    db_session.expire_all()
    held = db_session.get(Order, held_order["id"])
    free = db_session.get(Order, free_order["id"])
    assert (held.status, held.payment_status) == ("new", "pending")
    assert free.status == "cancelled"
    # 10 - 2 (held order) - 1 (free order) + 1 (free order restocked)
    assert shop.stock(product) == 8


# -- The user row lock in process_data_export --------------------------------

def test_a_second_export_request_waits_and_returns_the_first_export(
    client, db_session, export_builds, monkeypatch
):
    # Kills three mutants of app/services/gdpr.py process_data_export:
    #   row = await db.get(User, user.id, with_for_update=True)
    # -> with_for_update=None, -> with_for_update=False, and the argument
    # removed.  Without the lock the first request never takes the user row
    # (the hook below never fires), so the second request does not wait for
    # it and the test's "the first request locked the row" wait fails.
    #
    # With the lock, the first request holds the row while it decides, and
    # the second waits for its commit.  It then re-reads the row - the
    # current_user dependency hands out a detached snapshot - sees the
    # building entry and answers the same request id; only one build is
    # published.
    monkeypatch.setattr("app.services.email.send_gdpr_request_received", lambda *a, **k: True)
    buyer = Shop(client, db_session).buyer()

    first_locked = threading.Event()
    release_first = threading.Event()
    responses = {}
    errors = []

    def hold_first(conn, cursor, statement, *rest):
        lowered = statement.lower()
        if "from users" in lowered and "for update" in lowered and not first_locked.is_set():
            first_locked.set()
            release_first.wait(timeout=60)

    def request(label):
        try:
            with TestClient(app) as own_client:
                responses[label] = own_client.post(
                    f"{LEGAL}/data-request", json={"request_type": "export"},
                    headers=buyer.headers,
                )
        except BaseException as exc:  # noqa: BLE001 - worker thread: asserted on below
            errors.append(exc)

    hooked = async_engine.sync_engine
    event.listen(hooked, "after_cursor_execute", hold_first)
    threads = []
    try:
        first = threading.Thread(target=request, args=("first",))
        threads.append(first)
        first.start()
        assert first_locked.wait(timeout=15), (
            "the first export request never read the user row with SELECT ... FOR UPDATE"
        )
        second = threading.Thread(target=request, args=("second",))
        threads.append(second)
        second.start()
        assert _wait_until(lambda: _blocked_on_a_lock() >= 1), (
            "the second export request did not wait for the first to commit"
        )
        time.sleep(0.3)
        assert second.is_alive(), (
            "the second export request answered while the first held the user row"
        )
        assert first.is_alive(), "the first export request was not being held"
    finally:
        release_first.set()
        # Not before the joins: the first request is still inside hold_first,
        # and SQLAlchemy dispatches listeners by iterating their deque, so
        # removing one while that dispatch is suspended raises
        # "deque mutated during iteration" in the request it was meant to
        # hold (a 500, not the race the test is about). Once first_locked is
        # set the hook returns at once for every later statement anyway.
        for thread in threads:
            thread.join(timeout=60)
        event.remove(hooked, "after_cursor_execute", hold_first)

    if errors:
        raise errors[0]
    assert not any(thread.is_alive() for thread in threads)
    first_response = responses["first"]
    second_response = responses["second"]
    assert first_response.status_code == 200, first_response.text
    assert second_response.status_code == 200, second_response.text
    request_id = first_response.json()["request_id"]
    assert second_response.json()["request_id"] == request_id
    assert export_builds == [(buyer.user_id, request_id)]
    db_session.expire_all()
    entries = db_session.get(User, buyer.user_id).data_export_requests
    assert [entry["request_id"] for entry in entries] == [request_id]


# -- The row lock in _publish_export_build -----------------------------------

def test_a_failed_export_publish_keeps_a_concurrent_change_of_the_export_row(
    client, db_session, monkeypatch
):
    # Kills three mutants of app/services/gdpr.py _publish_export_build:
    #   await db.refresh(row, with_for_update=True)
    # -> with_for_update=None, -> with_for_update=False, and the argument
    # removed.
    #
    # After process_data_export commits the building entry, publishing to the
    # broker fails and the entry is marked failed.  Connection A holds the
    # user row and has an uncommitted change of data_export_requests (here a
    # second entry, as another writer adds or the erasure purge clears the
    # list).  With the lock the refresh waits for A's commit, reads the list
    # as it is after that change and marks only this request failed; without
    # it the refresh reads the older list, and the commit that follows A
    # writes that stale list back, dropping the concurrent change.
    monkeypatch.setattr("app.services.email.send_gdpr_request_received", lambda *a, **k: True)
    buyer = Shop(client, db_session).buyer()

    publishing = threading.Event()
    proceed = threading.Event()

    def fail_after_pause(args=None, **options):
        publishing.set()
        if not proceed.wait(timeout=30):
            raise AssertionError("the test never released the broker call")
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.build_gdpr_export, "apply_async", fail_after_pause)

    responses = {}
    errors = []

    def request():
        try:
            with TestClient(app) as own_client:
                responses["export"] = own_client.post(
                    f"{LEGAL}/data-request", json={"request_type": "export"},
                    headers=buyer.headers,
                )
        except BaseException as exc:  # noqa: BLE001 - worker thread: asserted on below
            errors.append(exc)

    thread = threading.Thread(target=request)
    marker = {
        "request_id": f"export_marker_{uuid.uuid4().hex}",
        "requested_at": utc_now().isoformat(),
        "status": "building",
        "expires_at": None,
    }
    holder = None
    try:
        thread.start()
        assert publishing.wait(timeout=15), "the export request never reached the broker publish"
        db_session.expire_all()
        [entry] = db_session.get(User, buyer.user_id).data_export_requests
        db_session.rollback()

        holder = TestingSessionLocal()
        holder.execute(
            text("SELECT id FROM users WHERE id = :id FOR UPDATE"), {"id": buyer.user_id}
        ).scalar_one()
        row = holder.get(User, buyer.user_id)
        changed = list(row.data_export_requests or [])
        changed.append(marker)
        row.data_export_requests = changed
        holder.flush()

        proceed.set()
        assert _wait_until(lambda: _blocked_on_a_lock() >= 1), (
            "the failed export publish did not block on the user row the other connection holds"
        )
    finally:
        if holder is not None:
            holder.commit()
            holder.close()
        proceed.set()
        thread.join(timeout=60)

    if errors:
        raise errors[0]
    assert not thread.is_alive()
    response = responses["export"]
    assert response.status_code == 503, response.text

    db_session.expire_all()
    entries = db_session.get(User, buyer.user_id).data_export_requests
    by_id = {item["request_id"]: item for item in entries}
    assert marker["request_id"] in by_id, (
        "the failed publish wrote back the stale export list it read before the other "
        "connection's change: the user row was not re-read under the row lock"
    )
    assert by_id[entry["request_id"]]["status"] == "failed"


# -- Writers that read a user row before changing it ---------------------------

def _run_while_the_users_are_held(user_ids, *requests):
    """Send the requests (through one client, so on one event loop, as one
    worker serves them) while another connection holds those user rows, and
    release the rows once every request waits for a lock: they all start from
    the same committed state."""
    responses = [None] * len(requests)

    def send(index, request):
        responses[index] = request()

    threads = [threading.Thread(target=send, args=pair) for pair in enumerate(requests)]
    holder = engine.connect()
    transaction = holder.begin()
    try:
        holder.execute(text("SELECT id FROM users WHERE id = ANY(:ids) FOR UPDATE"), {"ids": user_ids})
        for thread in threads:
            thread.start()
        assert _wait_until(lambda: _blocked_on_a_lock() >= len(requests))
    finally:
        transaction.rollback()
        holder.close()
        for thread in threads:
            thread.join(timeout=60)
    return responses


def test_two_administrators_cannot_both_erase_themselves(client, db_session, monkeypatch):
    monkeypatch.setattr("app.services.email.send_gdpr_request_received", lambda *a, **k: True)
    monkeypatch.setattr("app.services.email.send_gdpr_deletion_confirmation", lambda *a, **k: True)
    admins = [Shop(client, db_session).buyer() for _ in range(2)]
    for admin in admins:
        db_session.get(User, admin.user_id).role = "admin"
    db_session.commit()

    def erase(admin):
        return lambda: client.post(
            f"{LEGAL}/data-request", headers=admin.headers,
            json={"request_type": "deletion", "password": "Str0ngPass1"},
        )

    responses = _run_while_the_users_are_held([a.user_id for a in admins], *map(erase, admins))

    assert sorted(response.status_code for response in responses) == [200, 409]
    db_session.expire_all()
    assert db_session.query(User).filter(User.role == "admin", User.is_active).count() == 1


def test_consent_changes_made_at_once_are_all_recorded(client, db_session):
    buyer = Shop(client, db_session).buyer()

    responses = _run_while_the_users_are_held(
        [buyer.user_id],
        lambda: client.patch("/api/v1/users/me", json={"marketing_consent": True}, headers=buyer.headers),
        lambda: client.post(
            f"{LEGAL}/consent", headers=buyer.headers,
            json={"marketing_consent": True, "privacy_policy_accepted": False},
        ),
    )

    assert [response.status_code for response in responses] == [200, 200]
    db_session.expire_all()
    history = db_session.get(User, buyer.user_id).consent_history
    assert sorted(entry["type"] for entry in history) == ["marketing", "privacy_policy"]
