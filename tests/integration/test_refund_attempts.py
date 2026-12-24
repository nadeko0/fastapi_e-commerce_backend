"""Integration tests for RefundAttempt recording, parameter parity, 23-hour retry cutoff,
and IntegrityError race handling on both refund routes."""

import uuid
from datetime import UTC, datetime, timedelta

import freezegun.config
import pytest
from freezegun import freeze_time
from payment_support import Shop, new_key, reset_provider
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.clock import utc_now
from app.core.errors import ProblemType
from app.core.idempotency import PROVIDER_IDEMPOTENCY_WINDOW_HOURS
from app.models.order import Order
from app.models.payment import Payment
from app.models.payment_ledger import PaymentDispute, RefundAttempt
from app.services.payment.exceptions import PaymentProviderTimeoutError
from app.services.payment.stripe_provider import (
    TOKEN_PENDING_REFUND,
    TOKEN_REFUND_FAIL,
    StripePaymentProvider,
)
from app.services.payment.types import PaymentIntent, PaymentIntentStatus


@pytest.fixture(autouse=True)
def _fresh_provider():
    reset_provider()
    yield
    reset_provider()


@pytest.fixture
def shop(client, db_session):
    return Shop(client, db_session)


def _paid_order(shop: Shop, *, price="20.00", token="pm_card_visa"):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price=price, stock=10))
    pay = shop.pay(buyer, order["id"], token=token)
    assert pay.status_code == 200, pay.text
    (payment,) = shop.payments(order["id"])
    return order, payment


def _flagged_payment(shop: Shop, *, amount=2500, token="pm_card_visa"):
    buyer = shop.buyer()
    order = shop.order_of(buyer, shop.product(price=f"{amount / 100:.2f}", stock=10))
    order_row = shop.db.get(Order, order["id"])
    order_row.status = "cancelled"
    pi_id = f"pi_flagged_{uuid.uuid4().hex[:16]}"
    payment = Payment(
        order_id=order["id"],
        payment_intent_id=pi_id,
        amount=amount,
        amount_refunded=0,
        currency="USD",
        status="succeeded",
        requires_manual_review=True,
    )
    shop.db.add(payment)
    shop.db.commit()
    shop.db.refresh(payment)
    StripePaymentProvider._intents_by_id[pi_id] = PaymentIntent(
        id=pi_id,
        amount=amount,
        currency="USD",
        status=PaymentIntentStatus.SUCCEEDED,
        client_secret=f"{pi_id}_secret",
        payment_method=token,
    )
    return order["id"], payment


def _freeze_db_clocks(monkeypatch):
    monkeypatch.setattr(freezegun.config.settings, "default_ignore_list", [])

    def _stamp(session, _context, _instances):
        for obj in session.new:
            if hasattr(obj, "created_at") and obj.created_at is None:
                obj.created_at = utc_now()
            if hasattr(obj, "updated_at") and obj.updated_at is None:
                obj.updated_at = utc_now()

    event.listen(Session, "before_flush", _stamp)
    return _stamp


def _admin_refund_flagged(client, admin_headers, payment_id, key):
    return client.post(
        f"/api/v1/admin/payments/{payment_id}/refund",
        headers={**admin_headers, "Idempotency-Key": key},
    )


# --- Order refund route: POST /api/v1/orders/{id}/refund ----------------------


@pytest.mark.parametrize("amount,expected_cents", [(None, None), ("5.00", 500)])
def test_order_refund_records_attempt_and_sets_refund_id(shop, amount, expected_cents):
    order, payment = _paid_order(shop, price="20.00")
    admin = shop.admin()
    key = new_key()

    resp = shop.refund(admin, order["id"], amount=amount, key=key)
    assert resp.status_code == 200, resp.text

    shop.db.expire_all()
    attempts = (
        shop.db.query(RefundAttempt)
        .filter(RefundAttempt.payment_id == payment.id, RefundAttempt.idempotency_key == key)
        .all()
    )
    assert len(attempts) == 1
    assert attempts[0].amount == expected_cents
    assert attempts[0].refund_id == resp.json()["id"]


def test_order_refund_replay_sends_stored_amount_with_mock_parity(shop, monkeypatch):
    # The provider makes the refund and its answer is lost: nothing is recorded,
    # so the replay reaches the provider. Even after another partial refund changes remaining refundable on the charge,
    # replaying with the first key sends amount=None (the stored amount), matching
    # the mock's parameter-parity check instead of sending a computed integer.
    order, payment = _paid_order(shop, price="20.00", token=TOKEN_PENDING_REFUND)
    admin = shop.admin()
    key = new_key()

    seen_amounts, refunds = [], []
    real_create_refund = StripePaymentProvider.create_refund

    def _spy(self, *, payment_intent_id, amount=None, idempotency_key=None):
        seen_amounts.append(amount)
        refunds.append(real_create_refund(
            self,
            payment_intent_id=payment_intent_id,
            amount=amount,
            idempotency_key=idempotency_key,
        ))
        if len(refunds) == 1:
            raise PaymentProviderTimeoutError()
        return refunds[-1]

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _spy)

    first = shop.refund(admin, order["id"], amount=None, key=key)
    assert first.status_code == 503, first.text

    replay = shop.refund(admin, order["id"], amount=None, key=key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == refunds[0].id
    assert seen_amounts == [None, None]


def test_order_refund_same_key_different_amount_returns_409_without_provider_call(
    shop, monkeypatch
):
    order, _ = _paid_order(shop, price="20.00")
    admin = shop.admin()
    key = new_key()

    first = shop.refund(admin, order["id"], amount="5.00", key=key)
    assert first.status_code == 200, first.text

    def _no_provider_call(*args, **kwargs):
        raise AssertionError("provider must not be called when amount differs")

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _no_provider_call)

    for conflicting_amount in ("3.00", None):
        resp = shop.refund(admin, order["id"], amount=conflicting_amount, key=key)
        assert resp.status_code == 409, resp.text
        body = resp.json()
        assert body["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE
        assert body["detail"] == "Idempotency key already used with different refund parameters"


def test_order_refund_timeout_retried_at_22h_succeeds_and_at_24h_returns_409(
    shop, monkeypatch
):
    stamp = _freeze_db_clocks(monkeypatch)
    start = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    try:
        with freeze_time(start) as clock:
            order_22h, payment_22h = _paid_order(shop, price="20.00")
            order_24h, payment_24h = _paid_order(shop, price="20.00")
            admin = shop.admin()
            key_22h = new_key()
            key_24h = new_key()

            def _timeout(self, **kwargs):
                raise PaymentProviderTimeoutError("timed out")

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _timeout)
                assert shop.refund(admin, order_22h["id"], amount="5.00", key=key_22h).status_code == 503
                assert shop.refund(admin, order_24h["id"], amount=None, key=key_24h).status_code == 503

            shop.db.expire_all()
            a_22h = (
                shop.db.query(RefundAttempt)
                .filter(RefundAttempt.payment_id == payment_22h.id, RefundAttempt.idempotency_key == key_22h)
                .one()
            )
            a_24h = (
                shop.db.query(RefundAttempt)
                .filter(RefundAttempt.payment_id == payment_24h.id, RefundAttempt.idempotency_key == key_24h)
                .one()
            )
            assert a_22h.refund_id is None and a_22h.amount == 500
            assert a_24h.refund_id is None and a_24h.amount is None

            # At 22h (< 23h window), retry reaches the provider with the same key.
            clock.move_to(start + timedelta(hours=22))
            admin = shop.admin()
            seen_keys = []
            real_create_refund = StripePaymentProvider.create_refund

            def _spy(self, *, payment_intent_id, amount=None, idempotency_key=None):
                seen_keys.append((amount, idempotency_key))
                return real_create_refund(
                    self,
                    payment_intent_id=payment_intent_id,
                    amount=amount,
                    idempotency_key=idempotency_key,
                )

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _spy)
                resp_22h = shop.refund(admin, order_22h["id"], amount="5.00", key=key_22h)
            assert resp_22h.status_code == 200, resp_22h.text
            assert len(seen_keys) == 1
            assert seen_keys[0][0] == 500
            assert key_22h in seen_keys[0][1]

            shop.db.expire_all()
            assert shop.db.get(RefundAttempt, a_22h.id).refund_id == resp_22h.json()["id"]

            # At 24h (> 23h window), retry is refused without calling the provider.
            clock.move_to(start + timedelta(hours=24))
            admin = shop.admin()

            def _no_provider_call(*args, **kwargs):
                raise AssertionError("stale unresolved refund must not reach provider")

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _no_provider_call)
                resp_24h = shop.refund(admin, order_24h["id"], amount=None, key=key_24h)
            assert resp_24h.status_code == 409, resp_24h.text
            body = resp_24h.json()
            assert body["type"] == ProblemType.PAYMENT_ATTEMPT_UNRESOLVED
            assert body["title"] == "Payment attempt unresolved"
            assert "refund" in body["detail"].lower()
            assert "reconciliation" in body["detail"].lower()
            assert "Retry-After" not in resp_24h.headers
            assert "retry_after" not in body

            shop.db.expire_all()
            assert shop.db.get(RefundAttempt, a_24h.id).refund_id is None
    finally:
        event.remove(Session, "before_flush", stamp)


def test_order_refund_concurrent_integrity_error_re_reads_and_retries(shop, monkeypatch):
    order, payment = _paid_order(shop, price="20.00")
    admin = shop.admin()
    key = new_key()

    real_commit = Session.commit
    injected = False

    def _race_commit(self):
        nonlocal injected
        if not injected and any(isinstance(row, RefundAttempt) for row in self.new):
            injected = True
            # Simulate the winning concurrent request committing its RefundAttempt first.
            with Session(bind=self.get_bind()) as other:
                other.add(
                    RefundAttempt(
                        payment_id=payment.id,
                        idempotency_key=key,
                        amount=500,
                    )
                )
                real_commit(other)
            raise IntegrityError("INSERT INTO refund_attempts", {}, Exception("duplicate"))
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", _race_commit)

    resp = shop.refund(admin, order["id"], amount="5.00", key=key)
    assert resp.status_code == 200, resp.text
    assert injected is True

    shop.db.expire_all()
    attempt = (
        shop.db.query(RefundAttempt)
        .filter(RefundAttempt.payment_id == payment.id, RefundAttempt.idempotency_key == key)
        .one()
    )
    assert attempt.refund_id == resp.json()["id"]


def test_order_refund_provider_idempotency_error_on_same_key_across_order_payments(
    client, shop
):
    # An order with a flagged second charge and a paying charge: reusing the
    # same Idempotency-Key across the two payments of the same order hits
    # Stripe's IdempotencyError (different payment_intent for the same derived
    # provider key) and returns 409 idempotency-key-in-use.
    order, _ = _paid_order(shop, price="20.00")
    pi_flagged = f"pi_flagged_{uuid.uuid4().hex[:16]}"
    flagged = Payment(
        order_id=order["id"],
        payment_intent_id=pi_flagged,
        amount=2000,
        amount_refunded=0,
        currency="USD",
        status="succeeded",
        requires_manual_review=True,
    )
    shop.db.add(flagged)
    shop.db.commit()
    shop.db.refresh(flagged)
    StripePaymentProvider._intents_by_id[pi_flagged] = PaymentIntent(
        id=pi_flagged,
        amount=2000,
        currency="USD",
        status=PaymentIntentStatus.SUCCEEDED,
        client_secret=f"{pi_flagged}_secret",
    )

    admin = shop.admin()
    key = new_key()
    first = _admin_refund_flagged(client, admin, flagged.id, key)
    assert first.status_code == 200, first.text

    # Not answered with the flagged charge's refund, for the same amount either.
    for amount in (None, "20.00"):
        second = shop.refund(admin, order["id"], amount=amount, key=key)
        assert second.status_code == 409, second.text
        assert second.json()["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE


def test_order_refund_unrelated_integrity_error_is_not_swallowed(shop, monkeypatch):
    order, _ = _paid_order(shop, price="20.00")
    admin = shop.admin()
    key = new_key()

    real_commit = Session.commit

    def _refuse_attempt(self):
        if any(isinstance(row, RefundAttempt) for row in self.new):
            raise IntegrityError("INSERT INTO refund_attempts", {}, Exception("refused"))
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", _refuse_attempt)

    resp = shop.refund(admin, order["id"], amount="5.00", key=key)
    assert resp.status_code == 500


# --- Admin flagged payment refund route: POST /api/v1/admin/payments/{id}/refund ---


def test_admin_flagged_refund_records_attempt_and_sets_refund_id(client, shop):
    _, payment = _flagged_payment(shop, amount=2500)
    admin = shop.admin()
    key = new_key()

    resp = _admin_refund_flagged(client, admin, payment.id, key)
    assert resp.status_code == 200, resp.text

    shop.db.expire_all()
    attempt = (
        shop.db.query(RefundAttempt)
        .filter(RefundAttempt.payment_id == payment.id, RefundAttempt.idempotency_key == key)
        .one()
    )
    assert attempt.amount == 2500
    assert attempt.refund_id == resp.json()["id"]


def test_admin_flagged_refund_retry_uses_stored_amount_after_remaining_changes(
    client, shop, monkeypatch
):
    # First attempt times out with remaining_cents=2000 (due to a 500 lost dispute).
    # Before retrying, a late win clears the lost dispute so remaining_cents becomes
    # 2500; the retry must still send the stored 2000 so Stripe parameter parity matches.
    _, payment = _flagged_payment(shop, amount=2500)
    dispute = PaymentDispute(
        dispute_id=f"dp_{uuid.uuid4().hex}",
        payment_id=payment.id,
        amount=500,
        currency="USD",
        reason="fraudulent",
        status="lost",
    )
    shop.db.add(dispute)
    shop.db.commit()
    admin = shop.admin()
    key = new_key()

    # Pre-seed the provider with the original 2000 refund as if Stripe processed
    # the first request before the connection dropped, while local DB missed it.
    first_refund = StripePaymentProvider().create_refund(
        payment_intent_id=payment.payment_intent_id,
        amount=2000,
        idempotency_key=f"refund-order-{payment.order_id}:{key}",
    )

    def _timeout(self, **kwargs):
        raise PaymentProviderTimeoutError("lost response")

    with monkeypatch.context() as patched:
        patched.setattr(StripePaymentProvider, "create_refund", _timeout)
        first = _admin_refund_flagged(client, admin, payment.id, key)
    assert first.status_code == 503

    # Late win clears the lost dispute so remaining_cents increases from 2000 to 2500.
    shop.db.get(PaymentDispute, dispute.id).status = "won"
    shop.db.commit()

    seen_amounts = []
    real_create_refund = StripePaymentProvider.create_refund

    def _spy(self, *, payment_intent_id, amount=None, idempotency_key=None):
        seen_amounts.append(amount)
        return real_create_refund(
            self,
            payment_intent_id=payment_intent_id,
            amount=amount,
            idempotency_key=idempotency_key,
        )

    monkeypatch.setattr(StripePaymentProvider, "create_refund", _spy)
    retry = _admin_refund_flagged(client, admin, payment.id, key)
    assert retry.status_code == 200, retry.text
    assert retry.json()["id"] == first_refund.id
    assert seen_amounts == [2000]


def test_admin_flagged_refund_replay_with_refund_id_set_when_refundable(client, shop):
    # When a refund failed via webhook after being recorded, remaining_cents is
    # positive again; replaying the original key calls provider with stored amount
    # and returns the original refund.
    _, payment = _flagged_payment(shop, amount=2500, token=TOKEN_REFUND_FAIL)
    admin = shop.admin()
    key = new_key()

    first = _admin_refund_flagged(client, admin, payment.id, key)
    assert first.status_code == 200, first.text

    # Simulate refund.failed webhook arriving
    shop.webhook("refund.failed", {
        "id": first.json()["id"],
        "object": "refund",
        "payment_intent": payment.payment_intent_id,
        "amount": 2500,
        "currency": "usd",
        "status": "failed",
        "failure_reason": "expired_or_canceled_card",
    })

    replay = _admin_refund_flagged(client, admin, payment.id, key)
    assert replay.status_code == 200, replay.text
    assert replay.json()["id"] == first.json()["id"]


def test_admin_flagged_refund_timeout_retried_at_22h_and_at_24h_returns_409(
    client, shop, monkeypatch
):
    stamp = _freeze_db_clocks(monkeypatch)
    start = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    try:
        with freeze_time(start) as clock:
            _, p_22h = _flagged_payment(shop, amount=2500)
            _, p_24h = _flagged_payment(shop, amount=2500)
            admin = shop.admin()
            key_22h = new_key()
            key_24h = new_key()

            def _timeout(self, **kwargs):
                raise PaymentProviderTimeoutError("timed out")

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _timeout)
                assert _admin_refund_flagged(client, admin, p_22h.id, key_22h).status_code == 503
                assert _admin_refund_flagged(client, admin, p_24h.id, key_24h).status_code == 503

            # At 22h, retry calls provider with same key and stored amount.
            clock.move_to(start + timedelta(hours=22))
            admin = shop.admin()
            seen = []
            real_create_refund = StripePaymentProvider.create_refund

            def _spy(self, *, payment_intent_id, amount=None, idempotency_key=None):
                seen.append((amount, idempotency_key))
                return real_create_refund(
                    self,
                    payment_intent_id=payment_intent_id,
                    amount=amount,
                    idempotency_key=idempotency_key,
                )

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _spy)
                resp_22h = _admin_refund_flagged(client, admin, p_22h.id, key_22h)
            assert resp_22h.status_code == 200, resp_22h.text
            assert len(seen) == 1
            assert seen[0][0] == 2500
            assert key_22h in seen[0][1]

            # At 24h, retry is refused without calling provider.
            clock.move_to(start + timedelta(hours=24))
            admin = shop.admin()

            def _no_provider_call(*args, **kwargs):
                raise AssertionError("stale unresolved admin refund must not reach provider")

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _no_provider_call)
                resp_24h = _admin_refund_flagged(client, admin, p_24h.id, key_24h)
            assert resp_24h.status_code == 409, resp_24h.text
            body = resp_24h.json()
            assert body["type"] == ProblemType.PAYMENT_ATTEMPT_UNRESOLVED
            assert "refund" in body["detail"].lower()
            assert "reconciliation" in body["detail"].lower()
            assert "Retry-After" not in resp_24h.headers
    finally:
        event.remove(Session, "before_flush", stamp)


def test_admin_flagged_refund_concurrent_integrity_error_re_reads_and_retries(
    client, shop, monkeypatch
):
    _, payment = _flagged_payment(shop, amount=2500)
    admin = shop.admin()
    key = new_key()

    real_commit = Session.commit
    injected = False

    def _race_commit(self):
        nonlocal injected
        if not injected and any(isinstance(row, RefundAttempt) for row in self.new):
            injected = True
            with Session(bind=self.get_bind()) as other:
                other.add(
                    RefundAttempt(
                        payment_id=payment.id,
                        idempotency_key=key,
                        amount=2500,
                    )
                )
                real_commit(other)
            raise IntegrityError("INSERT INTO refund_attempts", {}, Exception("duplicate"))
        return real_commit(self)

    monkeypatch.setattr(Session, "commit", _race_commit)

    resp = _admin_refund_flagged(client, admin, payment.id, key)
    assert resp.status_code == 200, resp.text
    assert injected is True

    shop.db.expire_all()
    attempt = (
        shop.db.query(RefundAttempt)
        .filter(RefundAttempt.payment_id == payment.id, RefundAttempt.idempotency_key == key)
        .one()
    )
    assert attempt.refund_id == resp.json()["id"]


def test_admin_flagged_refund_provider_idempotency_error_on_same_key_across_order_payments(
    client, shop
):
    # Reverse direction: refund the paying charge first, then reuse the same
    # key on the flagged charge of the same order -> 409 idempotency-key-in-use.
    order, _ = _paid_order(shop, price="20.00")
    pi_flagged = f"pi_flagged_{uuid.uuid4().hex[:16]}"
    flagged = Payment(
        order_id=order["id"],
        payment_intent_id=pi_flagged,
        amount=2000,
        amount_refunded=0,
        currency="USD",
        status="succeeded",
        requires_manual_review=True,
    )
    shop.db.add(flagged)
    shop.db.commit()
    shop.db.refresh(flagged)
    StripePaymentProvider._intents_by_id[pi_flagged] = PaymentIntent(
        id=pi_flagged,
        amount=2000,
        currency="USD",
        status=PaymentIntentStatus.SUCCEEDED,
        client_secret=f"{pi_flagged}_secret",
    )

    admin = shop.admin()
    key = new_key()
    first = shop.refund(admin, order["id"], key=key)
    assert first.status_code == 200, first.text

    second = _admin_refund_flagged(client, admin, flagged.id, key)
    assert second.status_code == 409, second.text
    assert second.json()["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE


def test_order_refund_timeout_retried_at_exact_window_cutoff_returns_409(shop, monkeypatch):
    stamp = _freeze_db_clocks(monkeypatch)
    start = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
    try:
        with freeze_time(start) as clock:
            order, payment = _paid_order(shop, price="20.00")
            admin = shop.admin()
            key = new_key()

            def _timeout(self, **kwargs):
                raise PaymentProviderTimeoutError("timed out")

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _timeout)
                assert shop.refund(admin, order["id"], amount="5.00", key=key).status_code == 503

            clock.move_to(start + timedelta(hours=PROVIDER_IDEMPOTENCY_WINDOW_HOURS))
            admin = shop.admin()

            def _no_provider_call(*args, **kwargs):
                raise AssertionError("stale unresolved refund must not reach provider at cutoff")

            with monkeypatch.context() as patched:
                patched.setattr(StripePaymentProvider, "create_refund", _no_provider_call)
                resp = shop.refund(admin, order["id"], amount="5.00", key=key)

            assert resp.status_code == 409, resp.text
            assert resp.json()["type"] == ProblemType.PAYMENT_ATTEMPT_UNRESOLVED
            shop.db.expire_all()
            attempt = (
                shop.db.query(RefundAttempt)
                .filter(RefundAttempt.payment_id == payment.id, RefundAttempt.idempotency_key == key)
                .one()
            )
            assert attempt.refund_id is None
    finally:
        event.remove(Session, "before_flush", stamp)


def test_reusing_same_idempotency_key_across_different_orders_with_different_amounts_succeeds(
    shop,
):
    order_one, payment_one = _paid_order(shop, price="20.00")
    order_two, payment_two = _paid_order(shop, price="20.00")
    admin = shop.admin()
    key = new_key()

    first = shop.refund(admin, order_one["id"], amount="5.00", key=key)
    second = shop.refund(admin, order_two["id"], amount="10.00", key=key)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert first.json()["id"] != second.json()["id"]
    shop.db.expire_all()
    attempts = (
        shop.db.query(RefundAttempt)
        .filter(RefundAttempt.idempotency_key == key)
        .order_by(RefundAttempt.payment_id)
        .all()
    )
    assert [(a.payment_id, a.amount, a.refund_id) for a in attempts] == [
        (payment_one.id, 500, first.json()["id"]),
        (payment_two.id, 1000, second.json()["id"]),
    ]
