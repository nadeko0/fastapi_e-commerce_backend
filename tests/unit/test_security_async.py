"""The token helpers in app.core.security (async, on AsyncRedisService).

Redis key formats, fail-closed results when Redis cannot be told, refresh
rotation and reuse-detection rules, the logout and watermark behaviour.
tests/integration/test_sessions.py, test_auth_dependencies.py,
test_jwt_compat.py and test_security_time.py cover them through the routes.
"""

import asyncio
import time
from datetime import timedelta

import fakeredis
import jwt
import pytest
from freezegun import freeze_time

import app.core.database as database_module
import app.services.redis_async as redis_async
from app.core import security
from app.core.clock import utc_now
from app.core.config import settings
from app.core.security import (
    RefreshTokenError,
    RevocationUnavailable,
    blacklist_token,
    create_access_token,
    create_refresh_token,
    invalidate_tokens_issued_before_now,
    issue_refresh_token,
    logout,
    revoke_refresh_token,
    rotate_refresh_token,
)
from app.models.user import User


def _jti(token):
    return jwt.decode(token, options={"verify_signature": False})["jti"]


def _make_user(db_session, email="async.tokens@example.com", **overrides):
    defaults = {
        "email": email,
        "hashed_password": "hashed",
        "full_name": "Async Tokens",
        "gdpr_consent": True,
        "privacy_policy_accepted": True,
        "marketing_consent": False,
        "consent_history": [],
        "is_active": True,
        "created_at": utc_now(),
    }
    defaults.update(overrides)
    user = User(**defaults)
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return user


def _rotate(token):
    async def scenario():
        async with database_module.AsyncSessionLocal() as db:
            return await rotate_refresh_token(token, db)

    return asyncio.run(scenario())


@pytest.fixture
def unreachable(monkeypatch):
    """Redis refuses every connection."""
    server = fakeredis.FakeServer()
    server.connected = False
    monkeypatch.setattr(
        redis_async,
        "_create_client",
        lambda: fakeredis.FakeAsyncRedis(server=server, decode_responses=True),
    )


# --- issue / rotate -----------------------------------------------------------


def test_issue_registers_the_refresh_keys(fake_redis):
    token = asyncio.run(issue_refresh_token(7))

    payload = jwt.decode(token, options={"verify_signature": False})
    assert payload["type"] == "refresh"
    assert fake_redis.exists(f"refresh_active:{payload['jti']}") == 1
    assert payload["jti"] in fake_redis.smembers(f"refresh_family:{payload['family']}")
    assert payload["family"] in fake_redis.smembers("refresh_user:7")
    assert 0 < fake_redis.ttl(f"refresh_active:{payload['jti']}") <= (
        settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    )


def test_issue_refresh_token_handles_expired_family_and_clamps_ttl_to_one(fake_redis):
    """A rotation minted right at the family end still decodes and gets a 1s Redis TTL."""
    with freeze_time("2026-01-01 12:00:00"):
        past_auth_time = time.time() - settings.REFRESH_SESSION_MAX_DAYS * 86400 - 1
        token = asyncio.run(issue_refresh_token(7, family="fam-end", auth_time=past_auth_time))

        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY.get_secret_value(),
            algorithms=[settings.JWT_ALGORITHM],
            options={"verify_exp": False},
        )
        assert payload["exp"] < time.time()
        assert fake_redis.ttl(f"refresh_active:{payload['jti']}") == 1
        assert fake_redis.ttl("refresh_family:fam-end") == 1
        with pytest.raises(RefreshTokenError):
            _rotate(token)


def test_rotate_returns_a_new_pair_in_the_same_family(db_session, fake_redis):
    user = _make_user(db_session)
    token = asyncio.run(issue_refresh_token(user.id))
    family = jwt.decode(token, options={"verify_signature": False})["family"]

    access, refresh = _rotate(token)

    assert jwt.decode(access, options={"verify_signature": False})["sub"] == str(user.id)
    new = jwt.decode(refresh, options={"verify_signature": False})
    assert new["family"] == family
    assert new["jti"] != _jti(token)
    assert fake_redis.exists(f"refresh_active:{_jti(token)}") == 0
    assert fake_redis.exists(f"refresh_active:{new['jti']}") == 1


def test_replaying_a_rotated_token_revokes_the_whole_family(db_session, fake_redis):
    user = _make_user(db_session)
    token = asyncio.run(issue_refresh_token(user.id))
    _, newest = _rotate(token)

    with pytest.raises(RefreshTokenError, match="already used"):
        _rotate(token)

    assert fake_redis.exists(f"refresh_active:{_jti(newest)}") == 0
    with pytest.raises(RefreshTokenError):
        _rotate(newest)


@pytest.mark.parametrize("bad", ["garbage", "a.b.c"])
def test_rotate_refuses_a_token_that_does_not_decode(bad):
    with pytest.raises(RefreshTokenError, match="Could not validate"):
        _rotate(bad)


def test_rotate_refuses_an_access_token():
    with pytest.raises(RefreshTokenError, match="Not a refresh token"):
        _rotate(create_access_token(1))


@pytest.mark.parametrize("missing", ["jti", "family", "sub"])
def test_rotate_refuses_a_token_missing_a_claim(missing):
    claims = {
        "sub": "1",
        "type": "refresh",
        "jti": "j",
        "family": "f",
        "exp": int(time.time()) + 60,
    }
    del claims[missing]
    token = jwt.encode(claims, settings.JWT_SECRET_KEY.get_secret_value(), algorithm=settings.JWT_ALGORITHM)

    with pytest.raises(RefreshTokenError, match="Could not validate"):
        _rotate(token)


def test_a_token_that_was_never_registered_is_refused_and_burns_only_its_family(
    db_session, fake_redis
):
    user = _make_user(db_session)
    live = asyncio.run(issue_refresh_token(user.id))
    stray = create_refresh_token(user.id)

    with pytest.raises(RefreshTokenError, match="already used or invalid"):
        _rotate(stray)

    assert fake_redis.exists(f"refresh_active:{_jti(live)}") == 1


def test_rotate_refuses_a_token_issued_before_the_password_watermark(db_session):
    user = _make_user(db_session)
    token = asyncio.run(issue_refresh_token(user.id))
    time.sleep(0.01)
    assert asyncio.run(invalidate_tokens_issued_before_now(user.id)) is True

    with pytest.raises(RefreshTokenError, match="no longer valid"):
        _rotate(token)


def test_rotate_refuses_an_inactive_or_unknown_user(db_session):
    inactive = _make_user(db_session, is_active=False)
    with pytest.raises(RefreshTokenError, match="User not found or inactive"):
        _rotate(asyncio.run(issue_refresh_token(inactive.id)))

    with pytest.raises(RefreshTokenError, match="User not found or inactive"):
        _rotate(asyncio.run(issue_refresh_token(99999)))


def test_rotate_fails_closed_when_the_watermark_cannot_be_read(db_session, monkeypatch):
    user = _make_user(db_session)
    token = asyncio.run(issue_refresh_token(user.id))
    # Redis answers the jti lookup, then cannot be asked about the watermark
    # (is_token_superseded answers True for that: see test_redis_async.py).
    async def unreadable(user_id, issued_at):
        return True

    monkeypatch.setattr(security, "is_token_superseded", unreadable)

    with pytest.raises(RefreshTokenError, match="no longer valid"):
        _rotate(token)


# --- revoke -------------------------------------------------------------------


def test_revoke_refresh_token_revokes_the_family(fake_redis):
    first = asyncio.run(issue_refresh_token(7))
    family = jwt.decode(first, options={"verify_signature": False})["family"]
    second = asyncio.run(issue_refresh_token(7, family=family))

    assert asyncio.run(revoke_refresh_token(first)) is True

    assert fake_redis.exists(f"refresh_active:{_jti(first)}", f"refresh_active:{_jti(second)}") == 0
    assert fake_redis.exists(f"refresh_family:{family}") == 0
    # Idempotent.
    assert asyncio.run(revoke_refresh_token(first)) is True


def test_revoking_an_expired_token_still_revokes_its_family(fake_redis):
    # verify_exp is off: an expired refresh token can still be signed out.
    with freeze_time("2026-01-01 12:00:00") as clock:
        token = asyncio.run(issue_refresh_token(7))
        clock.tick(timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS + 1))
        assert asyncio.run(revoke_refresh_token(token)) is True


@pytest.mark.parametrize("token", ["garbage", "a.b.c"])
def test_revoking_something_that_is_not_a_token_is_a_no_op(token):
    assert asyncio.run(revoke_refresh_token(token)) is True


def test_revoking_a_signed_token_without_a_family_is_a_no_op():
    token = jwt.encode(
        {"sub": "1", "type": "refresh", "exp": int(time.time()) + 60},
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )
    assert asyncio.run(revoke_refresh_token(token)) is True


def test_revoking_a_signed_token_with_an_empty_family_is_a_no_op():
    token = jwt.encode(
        {"sub": "1", "type": "refresh", "family": "", "exp": int(time.time()) + 60},
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )
    assert asyncio.run(revoke_refresh_token(token)) is True


def test_revoke_reports_false_when_redis_cannot_be_told(unreachable):
    token = create_refresh_token(7)

    assert asyncio.run(revoke_refresh_token(token)) is False


# --- blacklist / watermark ----------------------------------------------------


def test_blacklist_token_uses_the_key_auth_reads(fake_redis):
    token = create_access_token(7)

    assert asyncio.run(blacklist_token(token, 600)) is True

    key = f"blacklist:jti:{_jti(token)}"
    assert fake_redis.get(key) == "1"
    assert 0 < fake_redis.ttl(key) <= 600
    assert asyncio.run(redis_async.is_token_blacklisted(f"jti:{_jti(token)}")) is True


def test_a_token_without_jti_is_not_blacklisted(fake_redis):
    # Nothing could look it up again: a token without a jti is not accepted
    # (ACCESS_TOKEN_REQUIRED_CLAIMS), so there is nothing to revoke.
    token = jwt.encode(
        {"sub": "7", "exp": int(time.time()) + 60},
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )

    assert asyncio.run(blacklist_token(token, 60)) is False

    assert fake_redis.keys("blacklist:*") == []


def test_a_token_that_does_not_verify_is_not_blacklisted(fake_redis):
    assert asyncio.run(blacklist_token("not.a.token", 60)) is False
    assert fake_redis.keys("blacklist:*") == []


def test_blacklist_reports_false_when_redis_cannot_be_told(unreachable):
    assert asyncio.run(blacklist_token(create_access_token(7), 60)) is False


def test_watermark_is_the_current_utc_epoch(fake_redis):
    before = time.time()
    assert asyncio.run(invalidate_tokens_issued_before_now(42)) is True
    after = time.time()

    watermark = float(fake_redis.get("pwd_changed:42"))
    assert before <= watermark <= after
    assert 0 < fake_redis.ttl("pwd_changed:42") <= settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400
    # A second call overwrites the same key.
    assert asyncio.run(invalidate_tokens_issued_before_now(42)) is True
    assert float(fake_redis.get("pwd_changed:42")) >= watermark


def test_watermark_reports_false_when_redis_cannot_be_told(unreachable):
    assert asyncio.run(invalidate_tokens_issued_before_now(42)) is False


# --- logout -------------------------------------------------------------------


def test_logout_blacklists_the_token_for_its_remaining_lifetime(fake_redis):
    token = create_access_token(7)

    asyncio.run(logout(token))

    ttl = fake_redis.ttl(f"blacklist:jti:{_jti(token)}")
    expected = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    assert expected - 60 <= ttl <= expected + 5


def test_logout_with_a_refresh_token_revokes_only_that_family(fake_redis):
    access = create_access_token(7)
    ended = asyncio.run(issue_refresh_token(7))
    other = asyncio.run(issue_refresh_token(7))

    asyncio.run(logout(access, ended))

    assert fake_redis.exists(f"refresh_active:{_jti(ended)}") == 0
    assert fake_redis.exists(f"refresh_active:{_jti(other)}") == 1
    assert fake_redis.exists("pwd_changed:7") == 0


def test_logout_without_a_refresh_token_signs_out_everywhere(fake_redis):
    access = create_access_token(7)
    first = asyncio.run(issue_refresh_token(7))
    second = asyncio.run(issue_refresh_token(7))
    bystander = asyncio.run(issue_refresh_token(8))

    asyncio.run(logout(access))

    assert fake_redis.exists(f"refresh_active:{_jti(first)}", f"refresh_active:{_jti(second)}") == 0
    assert fake_redis.exists(f"refresh_active:{_jti(bystander)}") == 1
    assert fake_redis.exists("pwd_changed:7") == 1


def test_logout_with_a_garbage_refresh_token_still_logs_out(fake_redis):
    access = create_access_token(7)

    asyncio.run(logout(access, "garbage"))

    assert fake_redis.exists(f"blacklist:jti:{_jti(access)}") == 1


def test_an_access_token_that_expired_on_the_way_is_still_blacklisted(fake_redis):
    with freeze_time("2026-01-01 12:00:00") as clock:
        token = create_access_token(1)
        clock.tick(timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES, seconds=1))
        asyncio.run(logout(token, "garbage"))

        key = f"blacklist:jti:{_jti(token)}"
        assert fake_redis.get(key) == "1"
        assert 0 < fake_redis.ttl(key) <= 1


def test_logout_clamps_subsecond_remaining_ttl_to_one_second(fake_redis):
    with freeze_time("2026-01-01 12:00:00") as clock:
        token = create_access_token(1)
        clock.tick(
            timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES) - timedelta(milliseconds=500)
        )
        asyncio.run(logout(token, "garbage"))

        key = f"blacklist:jti:{_jti(token)}"
        assert fake_redis.get(key) == "1"
        assert fake_redis.ttl(key) == 1


def test_logout_with_a_token_that_does_not_verify_raises(fake_redis):
    with pytest.raises(RevocationUnavailable, match="access token not blacklisted"):
        asyncio.run(logout("not.a.token"))


def test_logout_raises_when_redis_cannot_be_told(unreachable):
    with pytest.raises(RevocationUnavailable):
        asyncio.run(logout(create_access_token(7)))
    with pytest.raises(RevocationUnavailable):
        asyncio.run(logout(create_access_token(7), create_refresh_token(7)))


def test_logout_raises_at_each_step_that_redis_cannot_record(monkeypatch):
    access = create_access_token(7)

    async def fail(*args, **kwargs):
        return False

    with monkeypatch.context() as patched:
        patched.setattr(security.async_redis_service, "revoke_user_refresh_families", fail)
        with pytest.raises(RevocationUnavailable, match="families not revoked"):
            asyncio.run(logout(access))

    with monkeypatch.context() as patched:
        patched.setattr(security, "invalidate_tokens_issued_before_now", fail)
        with pytest.raises(RevocationUnavailable, match="not invalidated"):
            asyncio.run(logout(access))

    with monkeypatch.context() as patched:
        patched.setattr(security, "revoke_refresh_token", fail)
        with pytest.raises(RevocationUnavailable, match="family not revoked"):
            asyncio.run(logout(access, "anything"))


def test_logout_of_a_token_with_an_unreadable_subject_stops_after_the_blacklist(fake_redis):
    access = jwt.encode(
        {"sub": "not-a-number", "exp": int(time.time()) + 600, "jti": "j-1"},
        settings.JWT_SECRET_KEY.get_secret_value(),
        algorithm=settings.JWT_ALGORITHM,
    )

    asyncio.run(logout(access))

    assert fake_redis.exists("blacklist:jti:j-1") == 1
    assert fake_redis.keys("pwd_changed:*") == []


def test_logout_everywhere_leaves_exactly_these_keys(fake_redis):
    access = create_access_token(7)
    refresh = asyncio.run(issue_refresh_token(7))
    family = jwt.decode(refresh, options={"verify_signature": False})["family"]

    asyncio.run(logout(access))

    keys = {k.replace(_jti(access), "J") for k in fake_redis.keys("*") if not k.startswith("refresh_active")}
    assert keys == {"blacklist:jti:J", "pwd_changed:7", f"refresh_revoked:{family}"}
