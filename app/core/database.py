import logging
from collections.abc import AsyncGenerator
from contextlib import contextmanager, suppress
from typing import Annotated, Any

from fastapi import Depends, HTTPException, status
from psycopg.errors import DeadlockDetected, LockNotAvailable, QueryCanceled
from sqlalchemy import create_engine
from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    InterfaceError,
    OperationalError,
    SQLAlchemyError,
)
from sqlalchemy.exc import (
    TimeoutError as SATimeoutError,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.core.errors import Problem

logger = logging.getLogger(__name__)

# Defense-in-depth against connection-pool leaks (see the long comments in
# login() and register_user() in app/api/v1/users/auth.py and reset_password()
# in app/api/v1/users/password.py for the app-level fixes): even with every known code path fixed to release its
# connection before an await, FastAPI's own generator-dependency teardown
# (fastapi.concurrency.contextmanager_in_threadpool) has no `finally` around
# its yield - a cancellation delivered while a request is suspended anywhere
# in that yielded region skips `cm.__exit__` (i.e. `session.close()` of a
# sync generator dependency) entirely, with no exception raised and nothing left to catch. That
# is a property of FastAPI/anyio's cancellation model, not a bug in any one
# route, so no amount of route-level "close before the await" patching can
# make it impossible in general - only less likely by shrinking the window.
#
# Postgres itself can bound the damage: `idle_in_transaction_session_timeout`
# forcibly terminates any connection that sits idle inside an open
# transaction for longer than the timeout, at the server, regardless of
# whether the client-side app code ever gets a chance to run its own
# cleanup. Combined with DB_POOL_PRE_PING (settings.DB_POOL_PRE_PING,
# default True - see app/core/config.py), SQLAlchemy validates each
# connection with a cheap "SELECT 1" on checkout and transparently discards
# a connection Postgres has since killed rather than erroring, so a leaked
# connection self-heals within one checkout cycle after the timeout elapses
# instead of staying wedged (permanently exhausting the pool) until a manual
# restart. `statement_timeout` is set too, as the same kind of backstop for
# a single query/statement that never returns. `lock_timeout` ends the wait for
# a row another transaction holds much earlier: no transaction here holds one
# for seconds, so a longer wait means a stuck one, and each request behind it
# would keep its own connection for the full statement_timeout.
#
# SQLite (used by the whole test suite, and any other non-Postgres dialect)
# has no such session-level option, so this only applies when the configured
# DATABASE_URI is actually a Postgres URL - passing `options=...` connect
# args to sqlite3 would fail outright rather than being ignored.
def _build_connect_args(database_uri: str) -> dict[str, Any]:
    if database_uri.startswith(("postgresql", "postgres")):
        return {
            "options": (
                "-c idle_in_transaction_session_timeout=30000 "
                "-c statement_timeout=60000 "
                "-c lock_timeout=5000"
            ),
            "connect_timeout": 5,
        }
    return {}


_database_uri = settings.DATABASE_URI

_connect_args = _build_connect_args(_database_uri.get_secret_value())

_engine_kwargs = {
    "pool_size": settings.DB_POOL_SIZE,
    "max_overflow": settings.DB_MAX_OVERFLOW,
    "pool_timeout": settings.DB_POOL_TIMEOUT,
    "pool_pre_ping": settings.DB_POOL_PRE_PING,
    "pool_recycle": settings.DB_POOL_RECYCLE,
    "connect_args": _connect_args,
    "echo": settings.SQL_DEBUG,
    "echo_pool": False,
    "logging_name": None,
    "hide_parameters": not settings.SQL_DEBUG,
}

engine = create_engine(_database_uri.get_secret_value(), **_engine_kwargs)

SessionLocal = sessionmaker(
    autoflush=False,
    bind=engine,
    expire_on_commit=False
)

# The async engine: every route runs on an AsyncSession (get_async_db), so
# waiting for a connection or a query yields to the event loop instead of
# blocking it.
#
# The sync engine, SessionLocal and session_scope above are for code that
# runs off the event loop and shares sync ORM code with Celery: today the
# reconciliation thread in app/api/v1/admin/reconciliation.py (session_scope). Celery
# (app/tasks.py) and Alembic (migrations/env.py) build their own engines. The
# two pools here are separate, so a worker can hold up to
# 2 * (DB_POOL_SIZE + DB_MAX_OVERFLOW) Postgres connections.
#
# psycopg 3 is the driver for both: `postgresql+psycopg://` selects its sync
# or async mode depending on which create_*engine() is given the URL, so
# there is no second driver and no second DATABASE_URI. A DATABASE_URI that
# names a sync-only driver (e.g. postgresql+psycopg2://) fails right here,
# at import, rather than on the first request to an async route.
async_engine = create_async_engine(_database_uri.get_secret_value(), **_engine_kwargs)

AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    autoflush=False,
    # Same as SessionLocal: objects stay readable after commit. Under asyncio
    # this is not optional - touching an expired attribute would trigger a
    # lazy load, which cannot run outside an awaited call and raises
    # MissingGreenlet instead.
    expire_on_commit=False,
)

DATABASE_UNAVAILABLE_RETRY_AFTER = 5


def database_unavailable(exc: BaseException) -> Problem:
    """The 503 for a request that cannot reach the database (connection
    refused, lost, pool checkout timeout, or invalidated connection), or that
    lost to another one over a row (lock_timeout, deadlock).
    RFC 9110 15.6.4 with Retry-After: 5."""
    return Problem(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "The data is being changed by another request, please retry"
            if isinstance(getattr(exc, "orig", None), (DeadlockDetected, LockNotAvailable))
            else "The database is temporarily unavailable, please retry"
        ),
        retry_after=DATABASE_UNAVAILABLE_RETRY_AFTER,
    )


def is_database_unavailable_error(exc: BaseException | None) -> bool:
    """Return True if `exc` represents a temporary reachability/connection issue
    (connection refused, lost, pool checkout timeout, connection invalidated)
    or a lock not obtained (psycopg reports both as OperationalError) rather
    than a server bug or constraint violation (e.g. IntegrityError, ProgrammingError)."""
    while exc is not None:
        # A statement cancelled by statement_timeout is not a reachability issue:
        # the database is running and answered; the query was cancelled.
        if isinstance(getattr(exc, "orig", None), QueryCanceled):
            return False
        if isinstance(exc, (OperationalError, InterfaceError, SATimeoutError, DisconnectionError)):
            return True
        if isinstance(exc, DBAPIError) and bool(getattr(exc, "connection_invalidated", False)):
            return True
        if isinstance(exc, (ConnectionRefusedError, ConnectionResetError)):
            return True
        exc = exc.__cause__
    return False


# str(e) on a SQLAlchemy error includes the failing SQL statement
# and its bound parameter values by default - for an INSERT/UPDATE
# that's frequently user-submitted data (email, address, etc).
# Returning that verbatim in a 500 response leaks both PII and
# internal schema/query details to the client; log it in full
# server-side instead and return a generic message.
def _http_error(e: SQLAlchemyError, where: str) -> HTTPException:
    if is_database_unavailable_error(e):
        logger.error("Database unavailable in %s", where, exc_info=e)
        return database_unavailable(e)
    logger.error("Database error in %s", where, exc_info=e)
    return HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="A database error occurred",
    )


@contextmanager
def session_scope():
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except SQLAlchemyError as e:
        with suppress(SQLAlchemyError):
            session.rollback()
        raise _http_error(e, "session_scope") from e
    finally:
        session.close()


async def get_async_db() -> AsyncGenerator[AsyncSession]:
    # Commit on success, roll back and answer
    # with a 503 + Retry-After on a temporary database outage (connection
    # refused, lost, invalidated, pool timeout) or a generic 500 on a genuine
    # server bug (never the raw SQLAlchemy message - see session_scope above
    # for why). `async with` closes the session in this same task, including
    # when the request is cancelled, so the "cancelled before teardown ran"
    # leak described at the top of this module has no equivalent here.
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except SQLAlchemyError as e:
            with suppress(SQLAlchemyError):
                await session.rollback()
            raise _http_error(e, "get_async_db") from e


# The session dependency, declared once. scope="function" ends the session
# (commit, close) after the route returns but before the response is sent
# (see tests/integration/test_db_session_scope.py). Everything that takes
# a session names this callable with this scope, so FastAPI's per-request
# dependency cache shares one session between a route and the dependencies
# it uses (app.core.security).
DbSession = Annotated[AsyncSession, Depends(get_async_db, scope="function")]
