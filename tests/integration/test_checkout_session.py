"""
Tests for the Stripe Checkout Session (hosted-redirect) payment flow: the
mock provider's create_checkout_session/retrieve_checkout_session/
expire_checkout_session (app/services/payment/stripe_provider.py), the
POST /orders/{id}/checkout-session endpoint, and the checkout.session.*
branches of the webhook handler in app/api/v1/orders.py.

This flow is additional to, and does not replace, the existing
PaymentIntent-based /pay flow covered by test_payment.py - that suite is
untouched. Fixtures/helpers are reused from test_payment.py rather than
duplicated, since tests/ has no __init__.py (pytest's default "prepend"
import mode puts it on sys.path - see test_payment.py's own comment on
`from conftest import TestingSessionLocal` for the same mechanism).
"""
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import freezegun.config
import pytest
from freezegun import freeze_time
from sqlalchemy import event
from sqlalchemy.orm import Session
from test_payment import (
    ORDER_AMOUNT_CENTS,
    ORDER_CURRENCY_REPORTED,
    ORDERS_PREFIX,
    TOKEN_SUCCESS_DEFAULT,
    _age_attempts,
    _create_admin,
    _create_verified_buyer_with_order,
    _get_order,
    _get_payments,
    _payment_payload,
    _post_webhook,
    _sign,
    _with_idempotency_key,
)

from app.core.clock import utc_now
from app.core.config import settings
from app.core.errors import ProblemType
from app.core.security import create_access_token
from app.models.payment import Payment
from app.services.payment.exceptions import (
    CardError,
    IdempotencyError,
    InvalidRequestError,
    PaymentProviderTimeoutError,
)
from app.services.payment.stripe_provider import StripePaymentProvider
from app.services.payment.types import CheckoutSessionStatus


def CHECKOUT_SESSION_URL(order_id):
    return f"{ORDERS_PREFIX}/{order_id}/checkout-session"


# test_payment.py's autouse fixtures (mock-state reset, email-bug stub) are
# module-scoped by pytest - they do not apply across module boundaries, so
# this file needs its own copies rather than relying on the import above.


@pytest.fixture(autouse=True)
def _reset_stripe_mock_state():
    StripePaymentProvider.reset_mock_state()
    yield
    StripePaymentProvider.reset_mock_state()


@pytest.fixture(autouse=True)
def _stub_order_confirmation_email(monkeypatch):
    monkeypatch.setattr("app.api.v1.orders.create.send_order_received_email", lambda *a, **k: True)
    return


def _checkout_webhook_body(
    event_type: str,
    session_id: str,
    payment_intent_id: str | None = None,
    payment_status: str = "paid",
    event_id: str | None = None,
    amount_total: int = ORDER_AMOUNT_CENTS,
    currency: str = ORDER_CURRENCY_REPORTED,
) -> bytes:
    # A real checkout.session.* event always carries amount_total and
    # currency (what the session charges, cents and lowercase ISO code).
    # They default to what the order from _create_verified_buyer_with_order
    # costs; a test about a mismatch passes its own.
    event_id = event_id or f"evt_{uuid.uuid4().hex[:24]}"
    obj = {
        "id": session_id,
        "payment_status": payment_status,
        "amount_total": amount_total,
        "currency": currency,
    }
    if payment_intent_id is not None:
        obj["payment_intent"] = payment_intent_id
    return json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "created": int(time.time()),
            "data": {"object": obj},
        }
    ).encode()


# -- Provider-level (mock) behavior ------------------------------------------


class TestStripePaymentProviderCheckoutSession:
    def test_create_checkout_session_returns_open_session_with_url(self):
        provider = StripePaymentProvider()
        session = provider.create_checkout_session(
            amount=1999,
            currency="USD",
            idempotency_key=str(uuid.uuid4()),
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
        )
        assert session.id.startswith("cs_test_")
        assert session.url and session.id in session.url
        assert session.status == CheckoutSessionStatus.OPEN
        assert session.payment_status == "unpaid"
        assert session.amount_total == 1999
        assert session.payment_intent is None

    def test_create_checkout_session_requires_success_and_cancel_url(self):
        provider = StripePaymentProvider()
        with pytest.raises(InvalidRequestError):
            provider.create_checkout_session(
                amount=500,
                currency="USD",
                idempotency_key=str(uuid.uuid4()),
                success_url="",
                cancel_url="https://example.com/cancel",
            )

    def test_reused_idempotency_key_with_same_params_returns_same_session(self):
        provider = StripePaymentProvider()
        key = str(uuid.uuid4())
        first = provider.create_checkout_session(
            amount=800,
            currency="USD",
            idempotency_key=key,
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
        )
        second = provider.create_checkout_session(
            amount=800,
            currency="USD",
            idempotency_key=key,
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
        )
        assert first.id == second.id

    def test_reused_idempotency_key_with_different_amount_raises(self):
        provider = StripePaymentProvider()
        key = str(uuid.uuid4())
        provider.create_checkout_session(
            amount=800,
            currency="USD",
            idempotency_key=key,
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
        )
        with pytest.raises(IdempotencyError):
            provider.create_checkout_session(
                amount=900,
                currency="USD",
                idempotency_key=key,
                success_url="https://example.com/success",
                cancel_url="https://example.com/cancel",
            )

    def test_retrieve_unknown_session_raises_card_error(self):
        provider = StripePaymentProvider()
        with pytest.raises(CardError) as exc_info:
            provider.retrieve_checkout_session("cs_test_does_not_exist")
        assert exc_info.value.code == "resource_missing"

    def test_expire_open_session_marks_it_expired(self):
        provider = StripePaymentProvider()
        session = provider.create_checkout_session(
            amount=500,
            currency="USD",
            idempotency_key=str(uuid.uuid4()),
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
        )
        expired = provider.expire_checkout_session(session.id)
        assert expired.status == CheckoutSessionStatus.EXPIRED
        assert provider.retrieve_checkout_session(session.id).status == CheckoutSessionStatus.EXPIRED

    def test_expiring_an_already_expired_session_raises(self):
        provider = StripePaymentProvider()
        session = provider.create_checkout_session(
            amount=500,
            currency="USD",
            idempotency_key=str(uuid.uuid4()),
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
        )
        provider.expire_checkout_session(session.id)
        with pytest.raises(CardError):
            provider.expire_checkout_session(session.id)


# -- POST /orders/{id}/checkout-session --------------------------------------


class TestCreateCheckoutSessionEndpoint:
    def test_creates_session_for_valid_order(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]

        response = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=_with_idempotency_key(setup["headers"]))

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["order_id"] == order["id"]
        assert body["checkout_session_id"].startswith("cs_test_")
        assert body["url"]
        assert body["status"] == "pending"
        assert float(body["amount"]) == float(order["total_amount"])

        payments = _get_payments(db_session, order["id"])
        assert len(payments) == 1
        assert payments[0].checkout_session_id == body["checkout_session_id"]
        assert payments[0].checkout_session_url == body["url"]
        # Not yet a real PaymentIntent - a fresh Checkout Session has none
        # until the customer completes the hosted page (see
        # types.py's CheckoutSession docstring).
        assert payments[0].payment_intent_id.startswith("pending-")

    def test_answers_when_the_session_expires_as_sent_to_the_provider(self, client, db_session, monkeypatch):
        sent = []
        real_create = StripePaymentProvider.create_checkout_session

        def create_and_record(self, *args, **kwargs):
            sent.append(kwargs["expires_at"])
            return real_create(self, *args, **kwargs)

        monkeypatch.setattr(StripePaymentProvider, "create_checkout_session", create_and_record)
        setup = _create_verified_buyer_with_order(client, db_session)
        headers = _with_idempotency_key(setup["headers"])

        first = client.post(CHECKOUT_SESSION_URL(setup["order"]["id"]), headers=headers)
        replay = client.post(CHECKOUT_SESSION_URL(setup["order"]["id"]), headers=headers)

        assert first.status_code == 200, first.text
        body = first.json()
        expires_at = datetime.fromisoformat(body["expires_at"])
        assert sent == [int(expires_at.timestamp())]
        created_at = datetime.fromisoformat(body["created_at"]).replace(tzinfo=UTC)
        assert expires_at - created_at == timedelta(minutes=settings.CHECKOUT_SESSION_EXPIRE_MINUTES) - (
            timedelta(microseconds=created_at.microsecond))
        assert replay.json()["expires_at"] == body["expires_at"]

    def test_rejects_already_paid_order(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        pay_response = client.post(
            f"{ORDERS_PREFIX}/{order['id']}/pay",
            json=_payment_payload(order, token=TOKEN_SUCCESS_DEFAULT),
            headers=_with_idempotency_key(setup["headers"]),
        )
        assert pay_response.json()["status"] == "paid"

        response = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=_with_idempotency_key(setup["headers"]))
        assert response.status_code == 409
        assert "already paid" in response.json()["detail"].lower()

    def test_rejects_cancelled_order(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        admin = _create_admin(db_session)

        cancel_response = client.put(
            f"{ORDERS_PREFIX}/{order['id']}/status",
            json={"status": "cancelled"},
            headers=admin["headers"],
        )
        assert cancel_response.status_code == 200

        response = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=_with_idempotency_key(setup["headers"]))
        assert response.status_code == 409
        assert "cancelled" in response.json()["detail"].lower()

    def test_session_is_created_in_the_orders_currency(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]

        response = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=_with_idempotency_key(setup["headers"]))

        assert response.status_code == 200, response.text
        assert response.json()["currency"] == "USD"
        assert [p.currency for p in _get_payments(db_session, order["id"])] == ["USD"]

    def test_rejects_a_currency_other_than_the_orders(self, client, db_session):
        # The session used to be created in whatever currency the request
        # body named, for the order's amount: 19.99 JPY for a 19.99 USD order.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]

        response = client.post(
            CHECKOUT_SESSION_URL(order["id"]), json={"currency": "JPY"}, headers=_with_idempotency_key(setup["headers"])
        )

        assert response.status_code == 400
        assert "currency" in response.json()["detail"].lower()
        assert _get_payments(db_session, order["id"]) == []

    def test_unknown_order_returns_404(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        response = client.post(CHECKOUT_SESSION_URL(999999), headers=_with_idempotency_key(setup["headers"]))
        assert response.status_code == 404

    def test_idempotency_key_retry_returns_original_session(self, client, db_session):
        # Regression test for: a retried checkout-session request (client
        # timeout + retry, double click) with the same Idempotency-Key must
        # not create a second Checkout Session for the same order.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        headers = {**setup["headers"], "Idempotency-Key": "checkout-session-1"}

        first = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=headers)
        second = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=headers)

        assert first.status_code == 200
        assert second.status_code == 200
        assert (
            first.json()["checkout_session_id"]
            == second.json()["checkout_session_id"]
        )

        payments = _get_payments(db_session, order["id"])
        assert len(payments) == 1

    @pytest.mark.parametrize("field", ["success_url", "cancel_url"])
    @pytest.mark.parametrize(
        "bad_url",
        [
            "javascript:alert(document.cookie)",
            "data:text/html,<script>alert(1)</script>",
            "ftp://example.com/whatever",
            "not-a-url-at-all",
        ],
    )
    def test_rejects_non_http_redirect_urls(self, client, db_session, field, bad_url):
        # success_url/cancel_url are client-supplied redirect targets Stripe
        # sends the customer's browser to after a real payment - a
        # non-http(s) scheme here has no legitimate use and must be rejected
        # up front (422) rather than passed through to the payment provider.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]

        payload = {
            "success_url": f"{settings.FRONTEND_URL}/success",
            "cancel_url": f"{settings.FRONTEND_URL}/cancel",
        }
        payload[field] = bad_url

        response = client.post(
            CHECKOUT_SESSION_URL(order["id"]), json=payload, headers=_with_idempotency_key(setup["headers"])
        )

        assert response.status_code == 422

    @pytest.mark.parametrize("field", ["success_url", "cancel_url"])
    @pytest.mark.parametrize(
        "foreign_url",
        [
            "https://evil.example/phish",
            # Look like the frontend but are not on its origin.
            "https://localhost:3000.evil.example/",
            "https://localhost:3000@evil.example/",
            "http://evil.example\\@localhost:3000/",
            "https://localhost:3000/",  # other scheme
            "http://localhost:3001/",  # other port
            "http://localhost/",  # default port, not 3000
            " http://localhost:3000/",
        ],
    )
    def test_rejects_redirect_urls_off_the_frontend_origin(
        self, client, db_session, field, foreign_url
    ):
        # Any http(s) URL used to be accepted: a Stripe-hosted payment page,
        # trusted by the customer, sent them on to an address of the API
        # caller's choosing once they had paid (an open redirect). Only the
        # configured frontend's origin is accepted now (FRONTEND_URL,
        # http://localhost:3000 in the suite).
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]

        response = client.post(
            CHECKOUT_SESSION_URL(order["id"]), json={field: foreign_url}, headers=_with_idempotency_key(setup["headers"])
        )

        assert response.status_code == 422, response.text
        assert _get_payments(db_session, order["id"]) == []

    def test_frontend_urls_reach_the_provider_and_defaults_are_built_on_it(
        self, client, db_session, monkeypatch
    ):
        calls = []
        real_create = StripePaymentProvider.create_checkout_session

        def _spy(self, **kwargs):
            calls.append(kwargs)
            return real_create(self, **kwargs)

        monkeypatch.setattr(StripePaymentProvider, "create_checkout_session", _spy)
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        frontend = settings.FRONTEND_URL
        assert frontend == "http://localhost:3000"

        own = client.post(
            CHECKOUT_SESSION_URL(order["id"]),
            json={"success_url": f"{frontend}/thanks?order=1", "cancel_url": f"{frontend}/cart"},
            headers={**setup["headers"], "Idempotency-Key": "own-urls"},
        )
        _age_attempts(db_session, order["id"])  # so the second session may start
        defaults = client.post(
            CHECKOUT_SESSION_URL(order["id"]),
            headers={**setup["headers"], "Idempotency-Key": "default-urls"},
        )

        assert own.status_code == 200, own.text
        assert defaults.status_code == 200, defaults.text
        assert (calls[0]["success_url"], calls[0]["cancel_url"]) == (
            f"{frontend}/thanks?order=1", f"{frontend}/cart"
        )
        assert calls[1]["success_url"] == (
            f"{frontend}/checkout/success?session_id={{CHECKOUT_SESSION_ID}}"
        )
        assert calls[1]["cancel_url"] == f"{frontend}/checkout/cancel"

    def test_checkout_session_with_255_char_idempotency_key_succeeds(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        headers = {**setup["headers"], "Idempotency-Key": "c" * 255}

        first = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=headers)
        replay = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=headers)

        assert first.status_code == 200, first.text
        assert first.json()["checkout_session_id"].startswith("cs_test_")
        assert replay.status_code == 200, replay.text
        assert replay.json()["checkout_session_id"] == first.json()["checkout_session_id"]

    def test_unknown_checkout_attempt_retried_at_22h_reaches_provider_and_at_24h_returns_409(
        self, client, db_session, monkeypatch
    ):
        monkeypatch.setattr(freezegun.config.settings, "default_ignore_list", [])
        # Keep expires_at valid at 22 h (within Stripe's 24 h max) so the
        # 22 h retry completes end-to-end instead of failing expires_at validation.
        monkeypatch.setattr(settings, "CHECKOUT_SESSION_EXPIRE_MINUTES", 24 * 60)

        def _stamp(session, _context, _instances):
            for obj in session.new:
                if hasattr(obj, "created_at") and obj.created_at is None:
                    obj.created_at = utc_now()
                if hasattr(obj, "updated_at") and obj.updated_at is None:
                    obj.updated_at = utc_now()

        event.listen(Session, "before_flush", _stamp)
        start = datetime(2026, 11, 28, 12, 0, 0, tzinfo=UTC)
        try:
            with freeze_time(start) as clock:
                setup = _create_verified_buyer_with_order(client, db_session)
                buyer_id = setup["user"].id
                order_22h = setup["order"]
                clock.tick()  # another cart, not the one just ordered
                address_resp = client.get("/api/v1/users/addresses", headers=setup["headers"])
                address_id = address_resp.json()["items"][0]["id"]
                assert client.post(
                    "/api/v1/cart/items",
                    json={"product_id": setup["product"].id, "quantity": 1},
                    headers=setup["headers"],
                ).status_code == 200
                order_24h = client.post(
                    ORDERS_PREFIX,
                    json={"shipping_address_id": address_id},
                    headers=_with_idempotency_key(setup["headers"]),
                ).json()

                key_22h = f"cs-22h-{uuid.uuid4().hex}"
                key_24h = f"cs-24h-{uuid.uuid4().hex}"

                with monkeypatch.context() as patched:
                    def _timeout(self, **kwargs):
                        raise PaymentProviderTimeoutError("timed out")
                    patched.setattr(StripePaymentProvider, "create_checkout_session", _timeout)
                    assert client.post(
                        CHECKOUT_SESSION_URL(order_22h["id"]),
                        headers={**setup["headers"], "Idempotency-Key": key_22h},
                    ).status_code == 503
                    assert client.post(
                        CHECKOUT_SESSION_URL(order_24h["id"]),
                        headers={**setup["headers"], "Idempotency-Key": key_24h},
                    ).status_code == 503

                calls = []
                real_create = StripePaymentProvider.create_checkout_session

                def _spy(self, **kwargs):
                    calls.append(kwargs)
                    return real_create(self, **kwargs)

                monkeypatch.setattr(StripePaymentProvider, "create_checkout_session", _spy)

                # At 22 hours (under the 23 h cutoff), retry still reaches the provider.
                clock.move_to(start + timedelta(hours=22))
                headers_22h = {"Authorization": f"Bearer {create_access_token(buyer_id)}"}
                resp_22h = client.post(
                    CHECKOUT_SESSION_URL(order_22h["id"]),
                    headers={**headers_22h, "Idempotency-Key": key_22h},
                )
                assert resp_22h.status_code == 200, resp_22h.text
                assert resp_22h.json()["checkout_session_id"].startswith("cs_test_")
                assert len(calls) == 1

                # At 24 hours (past the 23 h cutoff), retry must NOT call the provider.
                clock.move_to(start + timedelta(hours=24))
                headers_24h = {"Authorization": f"Bearer {create_access_token(buyer_id)}"}
                calls.clear()
                resp_24h = client.post(
                    CHECKOUT_SESSION_URL(order_24h["id"]),
                    headers={**headers_24h, "Idempotency-Key": key_24h},
                )
                assert resp_24h.status_code == 409, resp_24h.text
                body = resp_24h.json()
                assert body["type"] == ProblemType.PAYMENT_ATTEMPT_UNRESOLVED
                assert body["title"] == "Payment attempt unresolved"
                assert "reconciliation" in body["detail"].lower()
                assert "Retry-After" not in resp_24h.headers
                assert "retry_after" not in body
                assert calls == []
                assert [p.status for p in _get_payments(db_session, order_24h["id"])] == ["unknown"]
        finally:
            event.remove(Session, "before_flush", _stamp)

    def test_sends_order_description_and_attempt_metadata_to_provider(
        self, client, db_session, monkeypatch
    ):
        """Session creation sends Order #id description and {order_id, payment_id} metadata so payment_intent events match."""
        calls = []
        real_create = StripePaymentProvider.create_checkout_session

        def _spy(self, **kwargs):
            calls.append(kwargs)
            return real_create(self, **kwargs)

        monkeypatch.setattr(StripePaymentProvider, "create_checkout_session", _spy)
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        # An earlier failed attempt makes the new payment's id differ from the
        # order's id, so swapped metadata fields would be caught.
        db_session.add(Payment(
            order_id=order["id"], provider="stripe", payment_intent_id="pi_earlier_failed",
            amount=ORDER_AMOUNT_CENTS, currency="USD", status="failed",
        ))
        db_session.commit()

        response = client.post(
            CHECKOUT_SESSION_URL(order["id"]),
            headers=_with_idempotency_key(setup["headers"]),
        )

        assert response.status_code == 200, response.text
        body = response.json()
        assert len(calls) == 1
        assert calls[0]["description"] == f"Order #{order['id']}"
        assert order["id"] != body["payment_id"]
        expected_metadata = {"order_id": str(order["id"]), "payment_id": str(body["payment_id"])}
        provider_session = StripePaymentProvider._sessions_by_id[body["checkout_session_id"]]
        assert provider_session.metadata == expected_metadata

        webhook_body = json.dumps({
            "id": f"evt_{uuid.uuid4().hex[:24]}",
            "type": "payment_intent.succeeded",
            "created": int(time.time()),
            "data": {
                "object": {
                    "id": f"pi_{uuid.uuid4().hex[:24]}",
                    "object": "payment_intent",
                    "amount": ORDER_AMOUNT_CENTS,
                    "amount_received": ORDER_AMOUNT_CENTS,
                    "currency": ORDER_CURRENCY_REPORTED,
                    "metadata": provider_session.metadata,
                }
            },
        }).encode()
        webhook_resp = _post_webhook(client, webhook_body, _sign(webhook_body))
        assert webhook_resp.status_code == 200, webhook_resp.text
        assert webhook_resp.json()["applied"] is True
        assert _get_order(db_session, order["id"]).payment_status == "paid"

    def test_replay_of_completed_checkout_session_reports_paid_status(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        headers = {**setup["headers"], "Idempotency-Key": f"cs-replay-{uuid.uuid4().hex[:12]}"}

        first = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=headers)
        assert first.status_code == 200, first.text
        session_id = first.json()["checkout_session_id"]

        webhook_body = _checkout_webhook_body(
            "checkout.session.completed",
            session_id,
            payment_intent_id=f"pi_{uuid.uuid4().hex[:24]}",
        )
        assert _post_webhook(client, webhook_body, _sign(webhook_body)).status_code == 200

        replay = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=headers)
        assert replay.status_code == 200, replay.text
        assert replay.json()["checkout_session_id"] == session_id
        assert replay.json()["status"] == "paid"

    def test_provider_idempotency_error_returns_idempotency_key_in_use_problem(
        self, client, db_session, monkeypatch
    ):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]

        def _raise_idempotency(self, **kwargs):
            raise IdempotencyError("Keys for idempotent requests can only be used once")

        monkeypatch.setattr(StripePaymentProvider, "create_checkout_session", _raise_idempotency)

        response = client.post(
            CHECKOUT_SESSION_URL(order["id"]),
            headers=_with_idempotency_key(setup["headers"]),
        )

        assert response.status_code == 409
        assert response.json()["type"] == ProblemType.IDEMPOTENCY_KEY_IN_USE


# -- Webhook: checkout.session.* ----------------------------------------------


class TestCheckoutSessionWebhook:
    def _create_session(self, client, headers, order):
        response = client.post(CHECKOUT_SESSION_URL(order["id"]), headers=_with_idempotency_key(headers))
        assert response.status_code == 200, response.text
        return response.json()

    def test_completed_event_marks_order_paid(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)
        pi_id = f"pi_{uuid.uuid4().hex[:24]}"

        body = _checkout_webhook_body(
            "checkout.session.completed", session["checkout_session_id"], payment_intent_id=pi_id
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        assert response.json()["applied"] is True

        db_order = _get_order(db_session, order["id"])
        assert db_order.payment_status == "paid"
        assert db_order.status == "confirmed"

        payments = _get_payments(db_session, order["id"])
        assert payments[0].status == "succeeded"
        # Backfilled from the session's payment_intent field, replacing the
        # "pending-..." placeholder set at session-creation time.
        assert payments[0].payment_intent_id == pi_id

    def test_completed_event_with_unpaid_status_is_not_applied(self, client, db_session):
        # Delayed/async payment methods can report checkout.session.completed
        # with payment_status="unpaid" - the real outcome arrives later via
        # checkout.session.async_payment_succeeded/_failed. Must not be
        # treated as a success.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)

        body = _checkout_webhook_body(
            "checkout.session.completed",
            session["checkout_session_id"],
            payment_status="unpaid",
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        assert response.json()["applied"] is False

        db_order = _get_order(db_session, order["id"])
        assert db_order.payment_status == "pending"

    def test_async_payment_succeeded_marks_order_paid(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)
        pi_id = f"pi_{uuid.uuid4().hex[:24]}"

        body = _checkout_webhook_body(
            "checkout.session.async_payment_succeeded",
            session["checkout_session_id"],
            payment_intent_id=pi_id,
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        assert response.json()["applied"] is True
        db_order = _get_order(db_session, order["id"])
        assert db_order.payment_status == "paid"

    def test_duplicate_completed_event_does_not_double_apply(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)
        event_id = f"evt_{uuid.uuid4().hex[:24]}"

        body = _checkout_webhook_body(
            "checkout.session.completed",
            session["checkout_session_id"],
            payment_intent_id=f"pi_{uuid.uuid4().hex[:24]}",
            event_id=event_id,
        )
        signature = _sign(body)

        first = _post_webhook(client, body, signature)
        second = _post_webhook(client, body, signature)

        assert first.status_code == 200
        assert first.json()["applied"] is True
        assert second.status_code == 200
        assert second.json()["status"] == "already_processed"

    def test_expired_event_marks_payment_failed(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)

        body = _checkout_webhook_body(
            "checkout.session.expired", session["checkout_session_id"], payment_status="unpaid"
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        assert response.json()["applied"] is True

        db_order = _get_order(db_session, order["id"])
        assert db_order.payment_status == "failed"

        payments = _get_payments(db_session, order["id"])
        assert payments[0].status == "failed"

    def test_async_payment_failed_marks_payment_failed(self, client, db_session):
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)

        body = _checkout_webhook_body(
            "checkout.session.async_payment_failed",
            session["checkout_session_id"],
            payment_status="unpaid",
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        db_order = _get_order(db_session, order["id"])
        assert db_order.payment_status == "failed"

    @pytest.mark.parametrize(
        "event_type", ["checkout.session.expired", "checkout.session.async_payment_failed"]
    )
    def test_stale_session_failure_does_not_unpay_an_order_paid_another_way(
        self, client, db_session, event_type
    ):
        # A Checkout Session was opened, then the order was paid through
        # /pay instead. When the abandoned session expired, Stripe's
        # checkout.session.expired set the whole order to failed: paid
        # money, an order that looked unpaid, open for a second payment.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)
        _age_attempts(db_session, order["id"])  # long enough not to block /pay
        paid = client.post(
            f"{ORDERS_PREFIX}/{order['id']}/pay",
            json=_payment_payload(order, token=TOKEN_SUCCESS_DEFAULT),
            headers=_with_idempotency_key(setup["headers"]),
        )
        assert paid.status_code == 200, paid.text

        body = _checkout_webhook_body(
            event_type, session["checkout_session_id"], payment_status="unpaid"
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        db_order = _get_order(db_session, order["id"])
        assert db_order.payment_status == "paid"
        assert db_order.status == "confirmed"
        by_session = {p.checkout_session_id: p.status for p in _get_payments(db_session, order["id"])}
        assert by_session[session["checkout_session_id"]] == "failed"

    def test_completed_for_cancelled_order_is_flagged_not_applied(self, client, db_session):
        # Mirrors test_webhook_success_for_cancelled_order_is_flagged_not_applied
        # in test_payment.py for the PaymentIntent flow: the order was
        # cancelled after the Checkout Session was created, and Stripe is
        # now reporting it completed - a genuine race, not a bug. Must not
        # silently mark a cancelled order as paid.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)
        admin = _create_admin(db_session)

        cancel_response = client.put(
            f"{ORDERS_PREFIX}/{order['id']}/status",
            json={"status": "cancelled"},
            headers=admin["headers"],
        )
        assert cancel_response.status_code == 200

        body = _checkout_webhook_body(
            "checkout.session.completed",
            session["checkout_session_id"],
            payment_intent_id=f"pi_{uuid.uuid4().hex[:24]}",
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        assert response.json()["applied"] is False
        assert response.json()["requires_manual_review"] is True

        db_order = _get_order(db_session, order["id"])
        assert db_order.status == "cancelled"
        assert db_order.payment_status == "pending"

        payments = _get_payments(db_session, order["id"])
        assert payments[0].requires_manual_review is True

    @pytest.mark.parametrize(
        "reported",
        [
            {"amount_total": ORDER_AMOUNT_CENTS + 100},
            {"currency": "eur"},
            {"amount_total": None, "currency": None},
        ],
        ids=["amount-differs", "currency-differs", "amount-and-currency-missing"],
    )
    def test_completed_event_that_does_not_match_the_order_is_flagged_not_applied(
        self, client, db_session, reported
    ):
        # Same rule as payment_intent.succeeded in test_payment.py: a session
        # that charged something other than the order's amount in the
        # order's currency does not mark the order paid.
        setup = _create_verified_buyer_with_order(client, db_session)
        order = setup["order"]
        session = self._create_session(client, setup["headers"], order)

        body = _checkout_webhook_body(
            "checkout.session.completed",
            session["checkout_session_id"],
            payment_intent_id=f"pi_{uuid.uuid4().hex[:24]}",
            **reported,
        )
        response = _post_webhook(client, body, _sign(body))

        assert response.status_code == 200
        assert response.json()["applied"] is False
        assert response.json()["requires_manual_review"] is True
        assert _get_order(db_session, order["id"]).payment_status == "pending"
        payments = _get_payments(db_session, order["id"])
        assert payments[0].status == "succeeded"
        assert payments[0].requires_manual_review is True

    def test_event_for_unknown_session_is_acknowledged_but_not_applied(self, client, db_session):
        body = _checkout_webhook_body(
            "checkout.session.completed", "cs_test_totally_unknown_to_us"
        )
        response = _post_webhook(client, body, _sign(body))
        assert response.status_code == 200
        assert response.json()["applied"] is False
