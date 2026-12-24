import logging
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from celery import Celery
from celery.exceptions import SoftTimeLimitExceeded
from celery.schedules import crontab
from celery.signals import (
    setup_logging as configure_celery_logging,
)
from sqlalchemy import (
    Select,
    String,
    cast,
    create_engine,
    exists,
    literal,
    or_,
    select,
    update,
)
from sqlalchemy.orm import Session, selectinload, sessionmaker

from app.core import celery_context
from app.core.clock import utc_now
from app.core.config import settings
from app.core.database import _build_connect_args
from app.core.logging_config import setup_logging
from app.core.security import get_password_hash
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_ledger import DISPUTE_CLOSED_STATUSES, PaymentDispute
from app.models.product import Product
from app.models.user import User
from app.schemas.order import OrderStatus
from app.services import stripe_event_redaction, stripe_events
from app.services.email import (
    send_gdpr_deletion_completed,
    send_gdpr_export_ready,
    send_low_stock_alert_email,
    send_order_cancellation_email,
)
from app.services.gdpr_export import (
    build_export,
    delete_expired_exports,
    delete_export_files,
    has_export_request,
    update_export_status,
)
from app.services.orders import (
    UNPAID_PAYMENT_STATUSES,
    cancel_order_and_restock,
    close_attempts_at_provider,
    close_leftover_attempts,
    has_unclosable_payment_attempt,
    is_anonymised_email,
    is_unpaid_and_new,
    open_payment_attempts,
    products_with_cached_stock,
)
from app.services.payment import get_payment_provider
from app.services.reconciliation import reconcile_payments
from app.services.redis import RedisService

logger = logging.getLogger(__name__)

# How long one run of cancel_expired_unpaid_orders goes on closing attempts: with
# Stripe unreachable each call waits for its timeouts and holds up the worker.
EXPIRY_PROVIDER_SECONDS = 60


def build_redis_broker_url(
    host: str, port: int, db: int, password: str | None = None
) -> str:
    """Build a redis:// broker URL, including auth when a password is
    configured. docker-compose.yml's redis service runs with
    --requirepass ${REDIS_PASSWORD} (app/services/redis.py's connection
    pool already authenticates with it), but this URL previously carried
    no credentials at all - a real worker pointed at that
    password-protected Redis would fail to connect. Local dev commonly
    runs Redis without a password, so an empty/None password must not
    produce a broken `redis://:@host:port/db` URL with a dangling empty
    auth segment - the `:<password>@` segment is only included when a
    password is actually set.

    The password is percent-encoded (`urllib.parse.quote`, safe="") before
    being embedded in the URL: it is an arbitrary operator-chosen secret
    (see .env.example / docker-compose's REDIS_PASSWORD), not guaranteed to
    be URL-safe. An unescaped `@`, `:`, `/`, `#`, or `%` in the password
    would otherwise be parsed as a URL delimiter (e.g. an `@` splitting the
    userinfo segment early) and either corrupt the host/port Celery connects
    to or silently truncate the password, rather than raising - a case
    Celery/kombu's own URL parser can't detect after the fact.
    """
    auth = f':{quote(password, safe="")}@' if password else ''
    return f'redis://{auth}{host}:{port}/{db}'


celery = Celery(
    'ecommerce_tasks',
    broker=build_redis_broker_url(
        settings.REDIS_HOST,
        settings.REDIS_PORT,
        settings.REDIS_DB,
        settings.REDIS_PASSWORD.get_secret_value() if settings.REDIS_PASSWORD is not None else None,
    ),
)

celery_context.register()

celery.conf.update(
    task_serializer='json',
    accept_content=['json'],
    result_serializer='json',
    timezone='UTC',
    enable_utc=True,
    worker_max_tasks_per_child=1000,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    # With late acks a task that is still running when the broker connection
    # drops can no longer be acknowledged and the broker redelivers it, so it
    # would run twice, possibly in parallel. True cancels the stale run; the
    # redelivered copy is the one that counts. This is the default in Celery 6.0.
    worker_cancel_long_running_tasks_on_connection_loss=True,
    task_default_queue='default',
    task_queues={
        'default': {},
        'emails': {},
        'cleanup': {},
        'stats': {},
        'payments': {},
    },
    # Keyed by the tasks' registered names. Every task below is declared with
    # an explicit name= ("process_stripe_event", not
    # "app.tasks.process_stripe_event"), and Celery matches routes,
    # annotations and beat entries against that name, not the import path.
    # These used to be written with an "app.tasks." prefix and so matched
    # nothing: routing only worked because each task also set queue= in its
    # decorator, and the rate limits were never applied at all. The routes
    # are now the one place a task's queue is set (queue= on the decorator
    # is deprecated in Celery 5 and removed in 6).
    task_routes={
        'cleanup_*': {'queue': 'cleanup'},
        'check_*': {'queue': 'stats'},
        'cancel_expired_unpaid_orders': {'queue': 'cleanup'},
        'process_stripe_event': {'queue': 'payments'},
        'sweep_stripe_events': {'queue': 'payments'},
    },
    # No glob patterns here: task_annotations is looked up by exact task
    # name (or '*' for all tasks), unlike task_routes.
    task_annotations={
        'cleanup_inactive_accounts': {'rate_limit': '10/m'},
    },
    broker_transport_options={
        'visibility_timeout': 3600,
        # The webhook route publishes process_stripe_event while Stripe waits
        # for its answer: a broker that does not answer must fail fast (the
        # event is stored and the sweeper publishes it), not hang the request.
        'socket_connect_timeout': 5,
        # kombu's default is None (no limit): a broker that accepts the
        # connection and then never answers would hang the publisher just
        # the same. Well above the 1 s BRPOP poll the worker uses.
        'socket_timeout': 10,
    },
    task_time_limit=300,
    task_soft_time_limit=240,
)

# Celery has its own DB engine, separate from app/core/database.py's (the
# FastAPI app and the worker are different processes) - it must not skip the
# same idle_in_transaction_session_timeout/statement_timeout/pool_pre_ping
# defense-in-depth that engine has (see the long comment on
# _build_connect_args in app/core/database.py for why). A task that raises,
# times out (task_time_limit above), or is killed mid-transaction leaks a
# connection exactly the same way a cancelled request can - confirmed live:
# running this worker locally left 2 Postgres connections stuck permanently
# idle-in-transaction (still stuck 38+ minutes later) because this engine
# had no timeout protection at all.
engine = create_engine(
    settings.DATABASE_URI.get_secret_value(),
    pool_size=settings.DB_POOL_SIZE,
    max_overflow=settings.DB_MAX_OVERFLOW,
    pool_timeout=settings.DB_POOL_TIMEOUT,
    pool_pre_ping=settings.DB_POOL_PRE_PING,
    pool_recycle=settings.DB_POOL_RECYCLE,
    echo=settings.SQL_DEBUG,
    hide_parameters=not settings.SQL_DEBUG,
    connect_args=_build_connect_args(settings.DATABASE_URI.get_secret_value()),
)
SessionLocal = sessionmaker(autoflush=False, bind=engine)


def _configure_logging(loglevel: int | None = None, **_: object) -> None:
    # Connected to Celery's setup_logging signal, so Celery leaves logging to
    # the application's JSON setup - and with it its own loggers, which then
    # inherited the root level (WARNING outside development): a worker
    # started with --loglevel=info printed no "Task ... received/succeeded"
    # and beat no "Sending due task". The command's --loglevel is for
    # Celery's loggers ("celery.*"), as Celery itself would apply it.
    setup_logging()
    if loglevel:
        logging.getLogger("celery").setLevel(loglevel)


configure_celery_logging.connect(_configure_logging, weak=False)

@contextmanager
def task_session() -> Iterator[Session]:
    # Every task must run its queries inside `with task_session() as db:`.
    # This replaced `db = next(get_db())` on a plain generator, which never
    # closed anything: the generator was discarded right after next(), and
    # the session's first query then opened a transaction that nothing ever
    # ended. Each task run left a connection "idle in transaction" until
    # Postgres killed it 30 s later (idle_in_transaction_session_timeout -
    # the defense described above was masking this, not preventing it).
    # Measured with a real worker: 14 task runs left 6 such connections, all
    # gone only after the 30 s timeout; with the context manager, none.
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


# Accounts anonymised per transaction by purge_expired_deletion_requests.
# One bcrypt hash per batch, not one per account: 100 hashes inside the
# batch's transaction (~0.3 s each at cost 12) kept the connection idle in
# transaction past idle_in_transaction_session_timeout (30 s), and the batch
# rolled back on every run.
PURGE_BATCH_SIZE = 100

def purge_expired_deletion_requests(db: Session, batch_size: int = PURGE_BATCH_SIZE) -> int:
    """
    Anonymizes accounts whose GDPR Article 17 erasure request has passed
    the grace period. This only targets users who explicitly requested
    deletion (data_deletion_requested=True) - it is not a general inactivity
    purge, so it uses DATA_DELETION_GRACE_PERIOD_DAYS (default: 1 day, to
    match what users are told at request time).

    Scrubs PII rather than hard-deleting the User row: User.orders and
    Address.user both cascade="all, delete-orphan", so db.delete(user)
    would also wipe the user's order/invoice history. Most EU member
    states require invoices retained ~10 years for tax purposes - Article
    17(3)(b) exempts data still needed for a legal obligation from
    erasure, so financial records must survive account erasure while the
    personal identifiers on them do not. Anonymizing in place keeps
    Order/OrderItem/Address rows (and the Order.shipping_address_id FK)
    intact for that retention requirement while removing anything that
    identifies the person.

    Extracted from the cleanup_inactive_accounts task so it can be unit
    tested against a session without going through Celery/the real DB.
    """
    grace_cutoff = utc_now() - timedelta(days=settings.DATA_DELETION_GRACE_PERIOD_DAYS)

    # selectinload(User.addresses): without it, `for address in
    # account.addresses` below lazy-loads addresses with one SELECT per
    # account (classic N+1) - fine for the single-user regression tests, but
    # this runs as a daily sweep over every account past the grace period,
    # so it does not stay fine at any real scale. selectinload issues one
    # extra query total (IN (...) over all matched account ids) instead of
    # one per account.
    #
    # Accounts already anonymised are excluded: data_deletion_requested is
    # never reset, and without this every daily run re-scrubbed and
    # re-hashed every account erased since the service went live, in one
    # transaction, until a run no longer fit task_soft_time_limit and
    # rolled back - every day, silently, with no new erasure getting
    # through. The marker is the email this function writes, matched
    # exactly (id included), so no column or migration is needed.
    anonymised_email = (
        literal("deleted-user-") + cast(User.id, String) + literal("@deleted.invalid")
    )
    pending = select(User).options(selectinload(User.addresses)).where(
        User.is_active == False,  # noqa: E712 - `not User.is_active` evaluates in
        # Python immediately instead of building a SQL clause and silently
        # produces an always-false filter; explicit `== False` is required.
        User.data_deletion_requested,
        User.data_deletion_date <= grace_cutoff,
        User.email != anonymised_email,
    ).order_by(User.id)

    purged = _anonymise_pending(db, pending, batch_size)
    _scrub_retained_order_snapshots(db, batch_size)
    return purged


ORDER_SNAPSHOT_MAX_HOLD_DAYS = 30


def _scrub_retained_order_snapshots(db: Session, batch_size: int = PURGE_BATCH_SIZE) -> int:
    """Scrubs ship_to_* address snapshots on finished orders of erased accounts,
    and unfinished orders older than ORDER_SNAPSHOT_MAX_HOLD_DAYS, unless a
    payment dispute is open (Art. 17(3)(b)/(e))."""
    cutoff_30d = utc_now() - timedelta(days=ORDER_SNAPSHOT_MAX_HOLD_DAYS)
    open_dispute = exists(
        select(PaymentDispute.id)
        .join(Payment, Payment.id == PaymentDispute.payment_id)
        .where(
            Payment.order_id == Order.id,
            PaymentDispute.status.notin_(DISPUTE_CLOSED_STATUSES),
        )
    )
    eligible = (
        select(Order.id)
        .join(User, User.id == Order.user_id)
        .where(
            # Anonymised already, whichever purge did it: a request still in
            # its grace period keeps the order as it is.
            User.email.like("%@deleted.invalid"),
            Order.ship_to_street.isnot(None),
            Order.ship_to_street != "REDACTED",
            ~open_dispute,
            or_(
                Order.status.notin_([OrderStatus.CONFIRMED, OrderStatus.PROCESSING, OrderStatus.SENT]),
                Order.created_at <= cutoff_30d,
            ),
        )
        .order_by(Order.id)
    )
    scrubbed = 0
    last_id = 0
    while True:
        ids = db.scalars(eligible.where(Order.id > last_id).limit(batch_size)).all()
        if not ids:
            break
        last_id = ids[-1]
        db.execute(
            update(Order)
            .where(Order.id.in_(ids))
            .values(
                ship_to_street="REDACTED",
                ship_to_city="REDACTED",
                ship_to_state="REDACTED",
                ship_to_postal_code="REDACTED",
                ship_to_delivery_phone=None,
                ship_to_delivery_instructions=None,
            )
        )
        scrubbed += len(ids)
        db.commit()
        if len(ids) < batch_size:
            break
    return scrubbed

def _anonymise_pending(
    db: Session,
    pending: Select[User],
    batch_size: int,
    due: Callable[[User], bool] | None = None,
) -> int:
    """Anonymises, batch by batch, the accounts `pending` selects (ordered by
    id), erases the stored Stripe events about their payments, and commits
    after each batch."""
    purged_count = 0
    last_id = 0
    while True:
        # Keyset pagination on id, not just "the next unscrubbed rows": a
        # row that somehow stayed unscrubbed is not picked up again, so the
        # loop always ends.
        accounts = db.scalars(pending.where(User.id > last_id).limit(batch_size)).all()
        if not accounts:
            break
        last_id = accounts[-1].id
        erased = [a for a in accounts if due is None or due(a)]
        # Read before the rows are anonymised; told only once it is committed.
        recipients = [a.email for a in erased if not is_anonymised_email(a.email)]
        # A random password nobody knows: one hash per batch is as unusable
        # as one per account. One hash (~0.3 s) inside the transaction, not
        # one per account (100 x 0.3 s outlasted the 30 s idle timeout).
        unusable_hash = get_password_hash(str(uuid4())) if erased else None
        for account in erased:
            assert unusable_hash is not None, "unusable_hash is computed when erased is non-empty"
            _anonymise_account(account, unusable_hash)
        stripe_event_redaction.redact_users_events(db, [a.id for a in erased])
        purged_count += len(erased)
        db.commit()
        for recipient in recipients:
            try:
                send_gdpr_deletion_completed(
                    recipient,
                    [
                        "Accounting and invoice records required by statutory retention obligations",
                        "Shipping address snapshots of active orders or open disputes",
                    ],
                )
            except Exception:
                # Never the address: a log line must not undo the erasure.
                logger.exception("Could not send a deletion completed email")
        if len(accounts) < batch_size:
            break
    return purged_count

def _anonymise_account(account: User, unusable_hash: str) -> None:
    account.email = f"deleted-user-{account.id}@deleted.invalid"
    account.hashed_password = unusable_hash
    account.full_name = None
    account.phone = None
    account.marketing_consent = False
    # Art. 7(1) evidence stays (type, granted, timestamp); who gave the
    # consent - network address and browser - does not. Reassigned, not
    # mutated in place: SQLAlchemy does not see in-place changes to a
    # plain JSON column.
    account.consent_history = [
        {**entry, "ip_address": None, "user_agent": None}
        for entry in account.consent_history or []
    ]
    account.data_export_requests = []

    # Every address, including the ones the user deleted earlier (soft
    # delete, is_active=False): those used to be skipped and kept their
    # street, city and postal code. Country stays for the tax records
    # of past orders.
    for address in account.addresses:
        address.street = "REDACTED"
        address.city = "REDACTED"
        address.state = "REDACTED"
        address.postal_code = "REDACTED"
        address.delivery_phone = None
        address.delivery_instructions = None
        address.is_active = False

@celery.task(
    name="cleanup_inactive_accounts",
)
def cleanup_inactive_accounts() -> int:
    with task_session() as db:
        return purge_expired_deletion_requests(db)

def purge_expired_retention(db: Session, batch_size: int = PURGE_BATCH_SIZE) -> int:
    """
    Applies USER_DATA_RETENTION_DAYS (GDPR Art. 5(1)(e), storage limitation).
    The privacy policy (GET /legal/privacy-policy, section 6) says "we keep
    your data for N days unless required longer by law, you request
    deletion, or there are legal proceedings"; it does not say from when,
    and keeping a live customer's account for N days from sign-up would
    delete everyone. The narrowest reading is applied: an account that is
    deactivated (is_active false: closed, not merely quiet) and has shown no
    activity (last_login, last_activity_date, which any change to the row
    refreshes) for the user's own data_retention_period days (the setting's
    value when unset) is anonymised exactly like an erasure request:
    personal identifiers go, orders and invoices stay (Art. 17(3)(b)), and
    the stored Stripe events about its payments are redacted. Active
    accounts and administrators are never touched. Accounts already
    anonymised, or being erased through a request, are left to
    purge_expired_deletion_requests / skipped. Idempotent; commits per
    batch.
    """
    anonymised_email = (
        literal("deleted-user-") + cast(User.id, String) + literal("@deleted.invalid")
    )
    pending = select(User).options(selectinload(User.addresses)).where(
        User.is_active == False,  # noqa: E712 - see purge_expired_deletion_requests
        User.role != "admin",
        User.email != anonymised_email,
    ).order_by(User.id)
    now = utc_now()

    def retention_has_passed(account: User) -> bool:
        # The period is per user (their own data_retention_period, the
        # setting's value when unset), so the comparison is made here, not in
        # SQL: the candidates are only the deactivated, not yet anonymised
        # accounts, and every purge shrinks that set.
        days = account.data_retention_period or settings.USER_DATA_RETENTION_DAYS
        last_seen = max(
            moment for moment in (
                account.last_login, account.last_activity_date, account.created_at
            ) if moment is not None
        )
        return now - last_seen > timedelta(days=days)

    purged = _anonymise_pending(db, pending, batch_size, retention_has_passed)
    logger.info("Retention purge anonymised %d account(s)", purged)
    return purged

@celery.task(
    name="cleanup_expired_retention",
)
def cleanup_expired_retention() -> int:
    with task_session() as db:
        return purge_expired_retention(db)

def expire_unpaid_orders(db: Session) -> int:
    """
    Cancels every order still new and unpaid UNPAID_ORDER_EXPIRE_MINUTES
    after it was placed, returning its stock through the same code as an
    admin's cancellation (cancel_order_and_restock). Stock is taken when an
    order is placed, so without this an order nobody pays for keeps its
    items out of sale until someone cancels it by hand.

    Each order is locked (FOR UPDATE SKIP LOCKED: one a request is working
    on right now is left for the next run), re-checked under the lock, and
    committed on its own, so a customer's cancel, an admin's, or a payment
    that lands at the same moment is never undone or doubled. A payment that
    completes after its order expired is flagged for manual review by the
    payment code, not applied. The customer is told by email.

    An error on one order is logged and the others go on. Orders without a
    payment attempt come first: they do not wait for Stripe.

    Extracted from the cancel_expired_unpaid_orders task so it can be tested
    against a session without Celery, like purge_expired_deletion_requests.
    """
    cutoff = utc_now() - timedelta(minutes=settings.UNPAID_ORDER_EXPIRE_MINUTES)
    candidates = list(
        db.scalars(
            select(Order.id).where(
                Order.status == OrderStatus.NEW,
                Order.payment_status.in_([s.value for s in UNPAID_PAYMENT_STATUSES]),
                Order.created_at < cutoff,
            )
            .order_by(exists().where(Payment.order_id == Order.id), Order.created_at)
        )
    )
    db.commit()

    stop_asking_at = time.monotonic() + EXPIRY_PROVIDER_SECONDS
    cancelled = 0
    for order_id in candidates:
        try:
            order = db.scalars(
                select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
            ).first()
            if order is None or not is_unpaid_and_new(order) or order.created_at >= cutoff:
                db.rollback()
                continue
            if has_unclosable_payment_attempt(db, order, spare_new_sessions=True):
                # Left for a later run: the attempt settles or stops being recent.
                db.rollback()
                continue
            attempts = open_payment_attempts(db, order_id)
            if attempts:
                # An open attempt can still be paid at the provider. It does not
                # extend the hold on the stock: closed first, so nothing is
                # charged for an order already restocked. No lock is held across
                # those calls, and an order whose attempt cannot be closed waits
                # for a later run.
                db.rollback()
                if time.monotonic() > stop_asking_at:
                    logger.warning("Closing payment attempts took too long, the rest waits for the next run")
                    break
                if not close_attempts_at_provider(get_payment_provider(), attempts):
                    continue
                order = db.scalars(
                    select(Order).where(Order.id == order_id).with_for_update(skip_locked=True)
                ).first()
                if order is None or not is_unpaid_and_new(order) or order.created_at >= cutoff:
                    db.rollback()
                    continue
            cancel_order_and_restock(db, order)
            # What the email needs is read before the commit: after it the
            # attributes are expired, and reading order.user would open a new
            # transaction that stays open through the SMTP call (a slow server
            # past idle_in_transaction_session_timeout ends the connection and
            # aborts the sweep).
            recipient = order.user.email
            notice = SimpleNamespace(
                id=order.id,
                status=order.status,
                payment_status=order.payment_status,
                created_at=order.created_at,
                total_amount=order.total_amount,
                currency=order.currency,
            )
            restocked = products_with_cached_stock(
                [(item.product_id, item.variant_id) for item in order.items]
            )
            db.commit()
            cancelled += 1
            # After the commit (a reader in between would cache the old stock
            # again). A failure is logged by RedisService and not raised: the
            # entry then lives at most PRODUCT_CACHE_TTL.
            cache = RedisService()
            for product_id in restocked:
                cache.invalidate_product_cache(product_id)
            if not is_anonymised_email(recipient):
                send_order_cancellation_email(recipient, notice)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            db.rollback()
            logger.exception("Order %s could not be expired", order_id)
    return cancelled

@celery.task(
    name="cancel_expired_unpaid_orders",
)
def cancel_expired_unpaid_orders() -> int:
    with task_session() as db:
        cancelled = expire_unpaid_orders(db)
        close_leftover_attempts(db, get_payment_provider())
        return cancelled

@celery.task(
    name="check_payment_reconciliation",
)
def check_payment_reconciliation(order_id: int | None = None) -> dict[str, Any]:
    """Compare our payments with the provider's and record the differences
    (app/services/reconciliation.py). Daily from beat; an admin can queue
    it, or run it for one order, through POST /admin/reconciliation/run."""
    with task_session() as db:
        return reconcile_payments(db, get_payment_provider(), order_id=order_id).as_dict()

@celery.task(
    bind=True,
    name="process_stripe_event",
    # No limit of Celery's own: the number of retries is counted on the
    # event (WebhookEvent.attempts, STRIPE_EVENT_MAX_RETRIES), where an
    # admin sees it and a replay resets it.
    max_retries=None,
)
def process_stripe_event(self: Any, event_id: str) -> dict[str, Any]:
    """Apply a stored Stripe event (see stripe_events.process_stored_event).
    The webhook route publishes it after storing the event, the sweeper
    publishes it for an event whose message was lost, and it publishes
    itself again, with a backoff, for an event it could not apply."""
    with task_session() as db:
        outcome = stripe_events.process_stored_event(db, event_id)
    if outcome.retry_in is not None:
        raise self.retry(countdown=outcome.retry_in)
    return outcome.result or {"status": outcome.state}

@celery.task(
    name="sweep_stripe_events",
)
def sweep_stripe_events() -> int:
    with task_session() as db:
        return stripe_events.enqueue_stuck_events(db)

@celery.task(
    name="check_low_stock",
)
def check_low_stock(threshold: int = 5) -> None:
    with task_session() as db:
        low_stock_products = db.scalars(
            select(Product).where(
                Product.is_active,
                Product.stock_quantity <= threshold,
            )
        ).all()

        # Loaded: end the transaction before the SMTP call.
        db.expunge_all()
        db.rollback()
        if low_stock_products:
            send_low_stock_alert_email(
                settings.ADMIN_EMAIL,
                low_stock_products
            )

# 'task' is the registered task name (see the note on task_routes above).
# With the "app.tasks." prefix these entries used to carry, beat published
# messages for four tasks no worker has: the worker logs "Received
# unregistered task" and drops them, so none of the periodic jobs ever ran.
#
# No cart sweep: every cart write is a SETEX, so Redis expires cart and
# guest-cart keys itself. The hourly cleanup_expired_carts task sent one TTL
# request per key looking for keys without an expiry, which nothing creates.
celery.conf.beat_schedule = {
    # Daily at a fixed time, not timedelta(days=1): that counts from the
    # start of beat, so every container re-create moved the next run a full
    # day back. 02:30 keeps clear of the 03:15 reconciliation.
    'cleanup-inactive-accounts': {
        'task': 'cleanup_inactive_accounts',
        'schedule': crontab(hour=2, minute=30),
    },
    'check-low-stock': {
        'task': 'check_low_stock',
        'schedule': timedelta(hours=4),
    },
    # Every 5 minutes, so an unpaid order holds its stock for at most
    # UNPAID_ORDER_EXPIRE_MINUTES plus 5.
    'cancel-expired-unpaid-orders': {
        'task': 'cancel_expired_unpaid_orders',
        'schedule': timedelta(minutes=5),
    },
    # Once a day, at a quiet hour, so a lost webhook or a Dashboard refund is
    # found by the next morning.
    'check-payment-reconciliation': {
        'task': 'check_payment_reconciliation',
        'schedule': crontab(hour=3, minute=15),
    },
    # Publishes the Stripe events whose task message was lost (the broker was
    # down when the webhook route stored them); see STRIPE_EVENT_SWEEP_*.
    'sweep-stripe-events': {
        'task': 'sweep_stripe_events',
        'schedule': timedelta(minutes=1),
    },
    # USER_DATA_RETENTION_DAYS (GDPR Art. 5(1)(e)); 02:45, between the
    # erasure purge (02:30) and the reconciliation (03:15).
    'cleanup-expired-retention': {
        'task': 'cleanup_expired_retention',
        'schedule': crontab(hour=2, minute=45),
    },
    # IDEMPOTENCY_KEY_TTL_HOURS: frees the keys that have expired.
    'cleanup-expired-idempotency-keys': {
        'task': 'cleanup_expired_idempotency_keys',
        'schedule': crontab(hour=3, minute=0),
    },
    # Deletes expired GDPR export zips (GDPR_EXPORT_EXPIRY_HOURS) and stale tmp files.
    'cleanup-expired-gdpr-exports': {
        'task': 'cleanup_expired_gdpr_exports',
        'schedule': timedelta(hours=1),
    },
}
# While the worker is down beat goes on publishing; one run does the work of all.
for _entry in celery.conf.beat_schedule.values():
    if isinstance(_entry['schedule'], timedelta):
        _entry['options'] = {'expires': _entry['schedule'].total_seconds() - 10}


def clear_expired_idempotency_keys(db: Session, batch_size: int = PURGE_BATCH_SIZE) -> int:
    """
    Expires the Idempotency-Keys of orders older than IDEMPOTENCY_KEY_TTL_HOURS
    (draft-ietf-httpapi-idempotency-key-header-08, section 2.3). The key and
    its fingerprint are set to NULL; the unique index on (user, key) then
    accepts the same value again, as a new key. Nothing is deleted and
    updated_at is left as it was (expiring a key is not a change of the order).

    Done by clearing, not by comparing created_at at lookup time, because the
    unique index would still refuse a second row under the old value.

    Only ORDER keys expire: POST /orders sends nothing to a provider. The key
    of a payment attempt (/pay, /checkout-session) is never cleared: Stripe
    keeps keys for at least 24 hours (and may keep them longer, or prune them
    after 24 hours), so a new local attempt under a cleared key could collide
    with the unique payment_intent_id; unresolved attempts stop retrying at
    Stripe after 23 hours in the routes instead. The sweep is daily, so an
    order key lives up to the TTL plus a day; it is never shorter.
    Idempotent; commits per batch of `batch_size` rows.

    Returns the number of keys cleared.
    """
    cutoff = utc_now() - timedelta(hours=settings.IDEMPOTENCY_KEY_TTL_HOURS)
    cleared = 0
    while True:
        ids = db.execute(
            select(Order.id).where(
                Order.idempotency_key.isnot(None),
                Order.created_at < cutoff,
            ).order_by(Order.id).limit(batch_size)
        ).scalars().all()
        if not ids:
            break
        db.execute(
            update(Order).where(Order.id.in_(ids)).values(
                idempotency_key=None,
                idempotency_fingerprint=None,
                updated_at=Order.updated_at,
            )
        )
        db.commit()
        cleared += len(ids)
    logger.info("Idempotency sweep cleared %d expired key(s)", cleared)
    return cleared


@celery.task(
    name="cleanup_expired_idempotency_keys",
)
def cleanup_expired_idempotency_keys() -> int:
    with task_session() as db:
        return clear_expired_idempotency_keys(db)


@celery.task(name="build_gdpr_export")
def build_gdpr_export(user_id: int, request_id: str) -> str:
    with task_session() as db:
        user = db.get(User, user_id)
        # Inactive: erasure requested meanwhile, the archive must not be kept.
        if user is None or not user.is_active or not has_export_request(user, request_id):
            delete_export_files(request_id)
            return "gone"
        user_email = user.email

        try:
            build_export(db, user_id, request_id)
        except Exception:
            logger.exception("Failed to build GDPR export %s for user %d", request_id, user_id)
            db.rollback()
            return update_export_status(db, user_id, request_id, status="failed")

        expires_at = utc_now() + timedelta(hours=settings.GDPR_EXPORT_EXPIRY_HOURS)
        result = update_export_status(db, user_id, request_id, status="ready", expires_at=expires_at)
        if result == "ready":
            send_gdpr_export_ready(user_email, request_id, expires_at)
        return result


@celery.task(name="cleanup_expired_gdpr_exports")
def cleanup_expired_gdpr_exports() -> int:
    return delete_expired_exports(utc_now())
