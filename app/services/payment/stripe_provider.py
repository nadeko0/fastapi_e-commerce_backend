"""
StripePaymentProvider - a mock Stripe integration.

The in-process mock of Stripe (the live provider is live_stripe_provider.py).
This class mirrors the real `stripe` Python SDK's call shapes as closely as
reasonable (PaymentIntent.create/confirm/retrieve, Refund.create,
Webhook.construct_event) so it demonstrates how a real integration would be
structured, but the outbound "network call" (`_simulate_network_call`) is a
no-op stub - no HTTP request is ever made. Tests monkeypatch `_simulate_network_call`
to inject a transport failure (see tests/integration/test_payment.py's timeout test).

Deterministic mock outcomes are selected by a small set of sentinel
`payment_method` (`pm_...`) or `confirmation_token` (`ctoken_...`) tokens,
deliberately named after Stripe's own published test card tokens (`pm_card_visa`,
`pm_card_visa_chargeDeclined`, `pm_card_authenticationRequired`, and their
mock `ctoken_card_*` equivalents) so the mock reads like real Stripe test-mode
usage: https://docs.stripe.com/testing
"""
import hashlib
import hmac
import threading
import time
import uuid
from typing import Any, ClassVar

from app.core.currencies import STRIPE_PRESENTMENT_CURRENCIES
from app.services.payment import mock_cards
from app.services.payment.attempts import STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH
from app.services.payment.base import PaymentProvider, webhook_event_from_payload
from app.services.payment.exceptions import (
    CardError,
    IdempotencyError,
    InvalidRequestError,
    SignatureVerificationError,
)
from app.services.payment.mock_cards import _resolve_confirmation_token
from app.services.payment.types import (
    CheckoutSession,
    CheckoutSessionStatus,
    PaymentIntent,
    PaymentIntentStatus,
    Refund,
    RefundStatus,
    WebhookEventData,
)

ASYNC_REFUND_TOKENS = mock_cards.ASYNC_REFUND_TOKENS
AUTHENTICATING_TOKENS = mock_cards.AUTHENTICATING_TOKENS
CTOKEN_DECLINE = mock_cards.CTOKEN_DECLINE
CTOKEN_REQUIRES_ACTION = mock_cards.CTOKEN_REQUIRES_ACTION
CTOKEN_SUCCESS_DEFAULT = mock_cards.CTOKEN_SUCCESS_DEFAULT
DECLINING_TOKENS = mock_cards.DECLINING_TOKENS
SUCCEEDING_TOKENS = mock_cards.SUCCEEDING_TOKENS
TOKEN_DECLINE = mock_cards.TOKEN_DECLINE
TOKEN_PENDING_REFUND = mock_cards.TOKEN_PENDING_REFUND
TOKEN_REFUND_FAIL = mock_cards.TOKEN_REFUND_FAIL
TOKEN_REQUIRES_ACTION = mock_cards.TOKEN_REQUIRES_ACTION
TOKEN_SUCCESS_DEFAULT = mock_cards.TOKEN_SUCCESS_DEFAULT

DEFAULT_WEBHOOK_TOLERANCE_SECONDS = 300

# Real Stripe amounts are always a non-negative integer number of the
# smallest currency unit and are rejected outright (InvalidRequestError) if
# they are a float/Decimal/string, negative, or zero (a $0 PaymentIntent is
# not chargeable - see https://docs.stripe.com/api/payment_intents/create).
# We additionally reject anything implausibly large as a sanity ceiling
# against integer-overflow-adjacent input; this is not Stripe's exact
# per-currency maximum (which varies), just a conservative guard.
MAX_AMOUNT = 999_999_999_99  # 999,999,999.99 in major units

# Every currency Stripe takes for payments: the presentment currencies
# https://docs.stripe.com/currencies lists for any account country (see
# app/core/currencies.py). It used to be a 38-code subset, while the
# configuration accepts every two-decimal one of them: a KES or AMD store
# started and the mock refused every payment. Anything else ("XYZ",
# "usd1", "dollars") is still refused rather than accepted for being
# three letters long.
VALID_CURRENCIES = STRIPE_PRESENTMENT_CURRENCIES


def _require_valid_amount(amount: Any) -> None:
    """Mirrors real Stripe's validation of the `amount` parameter: must be a
    plain int (never bool, float, Decimal, or numeric string - those are the
    classic "cents vs dollars"/float-rounding integration mistakes), a
    positive number of the smallest currency unit, and below our sanity
    ceiling."""
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise InvalidRequestError(
            f"Invalid integer: amount must be an int in the smallest currency "
            f"unit (e.g. cents), got {amount!r} ({type(amount).__name__})",
            param="amount",
            code="parameter_invalid_integer",
        )
    if amount <= 0:
        raise InvalidRequestError(
            f"Invalid positive integer: amount must be > 0, got {amount}",
            param="amount",
            code="parameter_invalid_integer",
        )
    if amount > MAX_AMOUNT:
        raise InvalidRequestError(
            f"Amount {amount} exceeds the maximum allowed amount ({MAX_AMOUNT})",
            param="amount",
            code="parameter_invalid_integer",
        )


def _require_valid_currency(currency: Any) -> None:
    """Rejects anything that is not a real, known 3-letter ISO 4217 currency
    code - not just anything matching a `^[A-Z]{3}$`-shaped string."""
    if not isinstance(currency, str) or currency.upper() not in VALID_CURRENCIES:
        raise InvalidRequestError(
            f"Invalid currency: {currency!r} is not a supported ISO 4217 "
            "currency code",
            param="currency",
            code="parameter_invalid_string",
        )


def _require_valid_idempotency_key(idempotency_key: str | None) -> None:
    """Rejects idempotency keys exceeding Stripe's 255-character limit."""
    if idempotency_key is not None and len(idempotency_key) > STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH:
        raise InvalidRequestError(
            f"Idempotency key cannot exceed {STRIPE_MAX_IDEMPOTENCY_KEY_LENGTH} characters",
            param="idempotency_key",
            code="parameter_invalid_string",
        )


class StripePaymentProvider(PaymentProvider):
    """
    Idempotency-key cache is intentionally a *class* attribute, not an
    instance attribute: on the real Stripe API, idempotency dedup happens on
    Stripe's servers (shared/global), not in our process. A fresh
    StripePaymentProvider() per request (the FastAPI Depends() pattern used
    elsewhere in this codebase, e.g. RedisService) must still see keys
    created by a previous request/instance.

    Tests must call `StripePaymentProvider.reset_mock_state()` between test
    cases to avoid idempotency keys leaking across tests.
    """

    _intents_by_key: ClassVar[dict[str, PaymentIntent]] = {}
    _intents_by_id: ClassVar[dict[str, PaymentIntent]] = {}
    _intent_params_by_key: ClassVar[dict[str, tuple[Any, ...]]] = {}
    _intent_errors_by_key: ClassVar[dict[str, CardError]] = {}
    _confirm_results_by_key: ClassVar[dict[str, tuple[tuple[str, str], PaymentIntent | CardError]]] = {}
    _create_calls: ClassVar[list[dict[str, Any]]] = []
    _confirm_calls: ClassVar[list[dict[str, Any]]] = []
    _sessions_by_key: ClassVar[dict[str, CheckoutSession]] = {}
    _sessions_by_id: ClassVar[dict[str, CheckoutSession]] = {}
    _refunds_by_key: ClassVar[dict[str, tuple[Refund, int | None]]] = {}
    _refunds_by_id: ClassVar[dict[str, Refund]] = {}
    # Real Stripe checks an Idempotency-Key and records its result as one step;
    # the routes call this mock from a thread pool.
    _refund_lock: ClassVar[threading.Lock] = threading.Lock()
    _disputed_intents: ClassVar[set[str]] = set()
    _lost_disputes_by_intent: ClassVar[dict[str, dict[str, int]]] = {}

    @classmethod
    def reset_mock_state(cls) -> None:
        cls._intents_by_key.clear()
        cls._intents_by_id.clear()
        cls._intent_params_by_key.clear()
        cls._intent_errors_by_key.clear()
        cls._confirm_results_by_key.clear()
        cls._create_calls.clear()
        cls._confirm_calls.clear()
        cls._sessions_by_key.clear()
        cls._sessions_by_id.clear()
        cls._refunds_by_key.clear()
        cls._refunds_by_id.clear()
        cls._disputed_intents.clear()
        cls._lost_disputes_by_intent.clear()

    @classmethod
    def open_dispute(cls, payment_intent_id: str) -> None:
        cls._disputed_intents.add(payment_intent_id)

    @classmethod
    def close_dispute(cls, payment_intent_id: str) -> None:
        cls._disputed_intents.discard(payment_intent_id)

    @classmethod
    def lose_dispute(
        cls, payment_intent_id: str, amount: int | None = None, dispute_id: str = "default"
    ) -> None:
        intent = cls._intents_by_id.get(payment_intent_id)
        disputed = intent.amount if amount is None and intent is not None else (amount or 0)
        cls._disputed_intents.discard(payment_intent_id)
        cls._lost_disputes_by_intent.setdefault(payment_intent_id, {})[dispute_id] = disputed

    @classmethod
    def win_dispute(cls, payment_intent_id: str, dispute_id: str = "default") -> None:
        cls._disputed_intents.discard(payment_intent_id)
        disputes = cls._lost_disputes_by_intent.get(payment_intent_id)
        if disputes is not None:
            disputes.pop(dispute_id, None)

    def _simulate_network_call(self) -> None:
        """No-op hook standing in for the real HTTP call to api.stripe.com.
        Tests monkeypatch this to raise PaymentProviderTimeoutError."""
        return

    # -- PaymentIntent -----------------------------------------------------

    def _validate_create_params(
        self,
        amount: int,
        currency: str,
        idempotency_key: str,
        payment_method: str | None,
        confirmation_token: str | None,
        confirm: bool,
        return_url: str | None,
    ) -> None:
        _require_valid_amount(amount)
        _require_valid_currency(currency)
        _require_valid_idempotency_key(idempotency_key)
        if return_url is not None and not confirm:
            raise InvalidRequestError(
                "return_url can only be used with confirm=True",
                param="return_url",
                code="parameter_invalid",
            )
        if confirmation_token is not None and not confirm:
            raise InvalidRequestError(
                "confirmation_token can only be used with confirm=True",
                param="confirmation_token",
                code="parameter_invalid",
            )
        if confirm and not payment_method and not confirmation_token:
            raise InvalidRequestError(
                "You cannot confirm this PaymentIntent because it's missing a payment method",
                code="payment_intent_unexpected_state",
            )

    def create_payment_intent(
        self,
        *,
        amount: int,
        currency: str,
        idempotency_key: str,
        payment_method: str | None = None,
        confirmation_token: str | None = None,
        confirm: bool = False,
        return_url: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> PaymentIntent:
        self._validate_create_params(
            amount, currency, idempotency_key, payment_method, confirmation_token, confirm, return_url
        )
        currency = currency.upper()
        self._create_calls.append({
            "amount": amount,
            "currency": currency,
            "idempotency_key": idempotency_key,
            "payment_method": payment_method,
            "confirmation_token": confirmation_token,
            "confirm": confirm,
            "return_url": return_url,
            "metadata": dict(metadata) if metadata is not None else None,
        })
        self._simulate_network_call()

        req_params = (
            amount,
            currency,
            confirm,
            confirmation_token,
            return_url,
            tuple(sorted((metadata or {}).items())),
            payment_method if confirm else None,
        )
        cached = self._intents_by_key.get(idempotency_key)
        if cached is not None:
            if self._intent_params_by_key.get(idempotency_key) != req_params:
                raise IdempotencyError(
                    f"Idempotency key '{idempotency_key}' has already been used "
                    "with different request parameters"
                )
            if idempotency_key in self._intent_errors_by_key:
                raise self._intent_errors_by_key[idempotency_key]
            return cached

        resolved_pm = (
            payment_method
            if payment_method is not None
            else (_resolve_confirmation_token(confirmation_token) if confirmation_token else None)
        )
        intent = PaymentIntent(
            id=f"pi_{uuid.uuid4().hex[:24]}",
            amount=amount,
            currency=currency,
            status=(PaymentIntentStatus.REQUIRES_CONFIRMATION if resolved_pm
                    else PaymentIntentStatus.REQUIRES_PAYMENT_METHOD),
            client_secret=f"pi_{uuid.uuid4().hex[:24]}_secret_{uuid.uuid4().hex[:16]}",
            payment_method=resolved_pm,
            idempotency_key=idempotency_key,
            metadata=dict(metadata or {}),
        )
        if confirm:
            try:
                self._confirm_intent(intent, return_url=return_url)
            except CardError as exc:
                self._store_intent(idempotency_key, req_params, intent, error=exc)
                raise
        self._store_intent(idempotency_key, req_params, intent)
        return intent

    def _store_intent(
        self,
        idempotency_key: str,
        req_params: tuple[Any, ...],
        intent: PaymentIntent,
        *,
        error: CardError | None = None,
    ) -> None:
        self._intents_by_key[idempotency_key] = intent
        self._intent_params_by_key[idempotency_key] = req_params
        self._intents_by_id[intent.id] = intent
        if error is not None:
            self._intent_errors_by_key[idempotency_key] = error

    def confirm_payment_intent(
        self,
        payment_intent_id: str,
        *,
        idempotency_key: str | None = None,
        return_url: str,
    ) -> PaymentIntent:
        _require_valid_idempotency_key(idempotency_key)
        self._confirm_calls.append({
            "payment_intent_id": payment_intent_id,
            "idempotency_key": idempotency_key,
            "return_url": return_url,
        })
        self._simulate_network_call()

        if idempotency_key is not None and idempotency_key in self._intents_by_key:
            raise IdempotencyError(
                f"Idempotency key '{idempotency_key}' has already been used "
                "with different request parameters"
            )
        confirm_params = (payment_intent_id, return_url)
        if idempotency_key is not None and idempotency_key in self._confirm_results_by_key:
            saved_params, outcome = self._confirm_results_by_key[idempotency_key]
            if saved_params != confirm_params:
                raise IdempotencyError(
                    f"Idempotency key '{idempotency_key}' has already been used "
                    "with different request parameters"
                )
            if isinstance(outcome, CardError):
                raise outcome
            return outcome

        intent = self._intents_by_id.get(payment_intent_id)
        if intent is None:
            raise CardError(
                f"No such payment_intent: '{payment_intent_id}'", code="resource_missing"
            )
        try:
            confirmed = self._confirm_intent(intent, return_url=return_url)
        except CardError as exc:
            if idempotency_key is not None:
                self._confirm_results_by_key[idempotency_key] = (confirm_params, exc)
            raise
        if idempotency_key is not None:
            self._confirm_results_by_key[idempotency_key] = (confirm_params, confirmed)
        return confirmed

    def _confirm_intent(self, intent: PaymentIntent, *, return_url: str | None) -> PaymentIntent:
        if intent.status == PaymentIntentStatus.SUCCEEDED:
            return intent

        if intent.status == PaymentIntentStatus.REQUIRES_ACTION:
            intent.next_action = None
            assert intent.payment_method is not None, "REQUIRES_ACTION implies a payment method was set"
            after_authentication = AUTHENTICATING_TOKENS.get(intent.payment_method)
            if after_authentication is not None:
                self._decline(intent, *after_authentication)
            intent.status = PaymentIntentStatus.SUCCEEDED
            intent.amount_received = intent.amount
            return intent

        token = intent.payment_method
        if not token:
            raise InvalidRequestError(
                "You cannot confirm this PaymentIntent because it's missing a payment method",
                code="payment_intent_unexpected_state",
            )
        if token in DECLINING_TOKENS:
            self._decline(intent, *DECLINING_TOKENS[token])
        if token in AUTHENTICATING_TOKENS:
            if return_url is None:
                raise InvalidRequestError(
                    "return_url is required when confirmation produces a redirect next_action",
                    param="return_url",
                    code="parameter_missing",
                )
            intent.status = PaymentIntentStatus.REQUIRES_ACTION
            intent.next_action = {
                "type": "redirect_to_url",
                "redirect_to_url": {
                    "url": f"https://checkout.stripe.com/mock/authenticate/{intent.id}",
                    "return_url": return_url,
                },
            }
            return intent

        intent.status = PaymentIntentStatus.SUCCEEDED
        intent.amount_received = intent.amount
        return intent

    @staticmethod
    def _decline(
        intent: PaymentIntent, code: str, decline_code: str | None, message: str
    ) -> None:
        """Declines `intent` as Stripe does: the intent stays, waiting for
        another payment method, with the error recorded on it, and the
        confirm call raises a card error."""
        intent.status = PaymentIntentStatus.REQUIRES_PAYMENT_METHOD
        intent.last_payment_error = {
            "code": code,
            "decline_code": decline_code,
            "message": message,
        }
        raise CardError(
            message,
            code=code,
            decline_code=decline_code,
            payment_intent_id=intent.id,
            client_secret=intent.client_secret,
        )

    def retrieve_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        self._simulate_network_call()
        intent = self._intents_by_id.get(payment_intent_id)
        if intent is None:
            raise CardError(
                f"No such payment_intent: '{payment_intent_id}'", code="resource_missing"
            )
        return intent

    def cancel_payment_intent(self, payment_intent_id: str) -> PaymentIntent:
        self._simulate_network_call()
        intent = self._intents_by_id.get(payment_intent_id)
        if intent is None:
            raise CardError(
                f"No such payment_intent: '{payment_intent_id}'", code="resource_missing"
            )
        if intent.status in (PaymentIntentStatus.SUCCEEDED, PaymentIntentStatus.CANCELED):
            raise CardError(
                f"PaymentIntent '{payment_intent_id}' cannot be canceled from status "
                f"'{intent.status.value}'",
                code="payment_intent_cancel_failed",
            )
        intent.status = PaymentIntentStatus.CANCELED
        return intent

    # -- Checkout Session ------------------------------------------------

    def create_checkout_session(
        self,
        *,
        amount: int,
        currency: str,
        idempotency_key: str,
        success_url: str,
        cancel_url: str,
        description: str | None = None,
        metadata: dict[str, Any] | None = None,
        expires_at: int | None = None,
    ) -> CheckoutSession:
        # Same validate-before-touching-state ordering as create_payment_intent:
        # a structurally invalid request never "reached Stripe" and must not
        # consume an idempotency key.
        _require_valid_amount(amount)
        _require_valid_currency(currency)
        _require_valid_idempotency_key(idempotency_key)
        if not success_url or not cancel_url:
            raise InvalidRequestError(
                "success_url and cancel_url are required to create a Checkout Session",
                param="success_url" if not success_url else "cancel_url",
                code="parameter_missing",
            )
        if expires_at is not None:
            now = int(time.time())
            if not isinstance(expires_at, int) or expires_at < now + 1800 or expires_at > now + 86400:  # type: ignore[redundant-expr]  # runtime guard for callers that pass an untyped value
                raise InvalidRequestError(
                    "expires_at must be an integer Unix timestamp between 30 minutes and 24 hours in the future",
                    param="expires_at",
                    code="parameter_invalid",
                )
        currency = currency.upper()  # as in create_payment_intent

        self._simulate_network_call()

        cached = self._sessions_by_key.get(idempotency_key)
        if cached is not None:
            if cached.amount_total != amount or cached.currency != currency:
                raise IdempotencyError(
                    f"Idempotency key '{idempotency_key}' has already been used "
                    "with different request parameters"
                )
            return cached

        session_id = f"cs_test_{uuid.uuid4().hex}"
        session = CheckoutSession(
            id=session_id,
            url=f"https://checkout.stripe.com/mock/pay/{session_id}",
            status=CheckoutSessionStatus.OPEN,
            payment_status="unpaid",
            amount_total=amount,
            currency=currency,
            payment_intent=None,
            idempotency_key=idempotency_key,
            metadata=dict(metadata or {}),
        )
        self._sessions_by_key[idempotency_key] = session
        self._sessions_by_id[session.id] = session
        return session

    def retrieve_checkout_session(self, session_id: str) -> CheckoutSession:
        self._simulate_network_call()
        session = self._sessions_by_id.get(session_id)
        if session is None:
            raise CardError(
                f"No such checkout.session: '{session_id}'", code="resource_missing"
            )
        return session

    def expire_checkout_session(self, session_id: str) -> CheckoutSession:
        self._simulate_network_call()
        session = self._sessions_by_id.get(session_id)
        if session is None:
            raise CardError(
                f"No such checkout.session: '{session_id}'", code="resource_missing"
            )
        if session.status != CheckoutSessionStatus.OPEN:
            # Mirrors real Stripe: only an open Session can be expired -
            # already-complete or already-expired is a no-op error, not a
            # silent success.
            raise CardError(
                f"Checkout Session '{session_id}' cannot be expired from status "
                f"'{session.status.value}'",
                code="checkout_session_expire_failed",
            )
        session.status = CheckoutSessionStatus.EXPIRED
        return session

    # -- Refund --------------------------------------------------------

    def create_refund(
        self,
        *,
        payment_intent_id: str,
        amount: int | None = None,
        idempotency_key: str | None = None,
    ) -> Refund:
        with self._refund_lock:
            return self._create_refund(
                payment_intent_id=payment_intent_id,
                amount=amount,
                idempotency_key=idempotency_key,
            )

    def _create_refund(
        self,
        *,
        payment_intent_id: str,
        amount: int | None = None,
        idempotency_key: str | None = None,
    ) -> Refund:
        _require_valid_idempotency_key(idempotency_key)
        if amount is not None and (isinstance(amount, bool) or not isinstance(amount, int)):
            raise InvalidRequestError(
                f"Invalid integer: amount must be an int in the smallest currency "
                f"unit (e.g. cents), got {amount!r} ({type(amount).__name__})",
                param="amount",
                code="parameter_invalid_integer",
            )

        self._simulate_network_call()

        # Same idempotency-cache pattern as create_payment_intent/
        # create_checkout_session above: without this, a caller that retries
        # a refund request (client timeout, double-click "Refund") with the
        # same Idempotency-Key would create a second, distinct Refund each
        # time it retries - real Stripe dedupes by idempotency key on its
        # servers, so the mock must too, or tests (and callers) relying on
        # that guarantee would pass against the mock while a real
        # integration double-refunds.
        if idempotency_key is not None:
            cached = self._refunds_by_key.get(idempotency_key)
            if cached is not None:
                cached_refund, cached_amount = cached
                if cached_refund.payment_intent != payment_intent_id or cached_amount != amount:
                    raise IdempotencyError(
                        f"Idempotency key '{idempotency_key}' has already been used "
                        "with different request parameters"
                    )
                return cached_refund

        if payment_intent_id in self._disputed_intents:
            raise CardError(
                f"Charge '{payment_intent_id}' has an open dispute; it cannot be refunded",
                code="charge_disputed",
            )

        intent = self._intents_by_id.get(payment_intent_id)
        if intent is None:
            raise CardError(
                f"No such payment_intent: '{payment_intent_id}'", code="resource_missing"
            )
        if intent.status != PaymentIntentStatus.SUCCEEDED:
            raise CardError(
                "Only a succeeded payment_intent can be refunded", code="invalid_request"
            )

        lost_amount = sum(self._lost_disputes_by_intent.get(payment_intent_id, {}).values())
        refundable = intent.amount - intent.amount_refunded - lost_amount
        refund_amount = amount if amount is not None else refundable
        if refund_amount <= 0 or refund_amount > refundable:
            raise CardError(
                f"Refund amount ({refund_amount}) exceeds the refundable amount "
                f"({refundable})",
                code="invalid_request",
            )

        intent.amount_refunded += refund_amount
        # A card from the guide's "Refunds" table starts its refund in the
        # status the guide gives (pending for pm_card_pendingRefund); every
        # other refund succeeds at once. settle_refund moves it on.
        first_status = ASYNC_REFUND_TOKENS.get(
            intent.payment_method, (RefundStatus.SUCCEEDED, RefundStatus.SUCCEEDED, "")
        )[0]
        refund = Refund(
            id=f"re_{uuid.uuid4().hex[:24]}",
            payment_intent=payment_intent_id,
            amount=refund_amount,
            currency=intent.currency,
            status=first_status,
        )
        self._refunds_by_id[refund.id] = refund
        if idempotency_key is not None:
            self._refunds_by_key[idempotency_key] = (refund, amount)
        return refund

    def list_refunds(self, payment_intent_id: str) -> list[Refund]:
        self._simulate_network_call()
        return [
            Refund(
                id=r.id, payment_intent=r.payment_intent, amount=r.amount,
                currency=r.currency, status=r.status, provider_status=r.status.value,
            )
            for r in self._refunds_by_id.values()
            if r.payment_intent == payment_intent_id
        ]

    @classmethod
    def settle_refund(cls, refund_id: str) -> dict[str, Any]:
        """Test hook for Stripe finishing an asynchronous refund "some time
        later" (docs.stripe.com/testing, "Refunds"): pm_card_pendingRefund's
        refund goes from pending to succeeded and Stripe sends
        refund.updated; pm_card_refundFail's from succeeded to failed, the
        amount becomes refundable again, and Stripe sends refund.failed.

        Updates the refund the mock holds and returns the event Stripe would
        send, as the webhook's parsed JSON body (Stripe's wire format: a
        lower-case currency). To post it:
        body = json.dumps(event).encode(); header = sign_payload(body, secret).
        """
        refund = cls._refunds_by_id.get(refund_id)
        if refund is None:
            raise CardError(f"No such refund: '{refund_id}'", code="resource_missing")
        intent = cls._intents_by_id[refund.payment_intent]
        plan = ASYNC_REFUND_TOKENS.get(intent.payment_method)
        if plan is None or refund.status != plan[0]:
            raise ValueError(f"Refund {refund_id} has nothing left to settle")
        _, final_status, event_type = plan
        refund.status = final_status
        failure_reason = None
        if final_status == RefundStatus.FAILED:
            # The money did not go back to the customer: it can be refunded
            # again. "unknown" is one of the Refund object's documented
            # failure_reason values; the guide does not say which this card
            # reports.
            intent.amount_refunded -= refund.amount
            failure_reason = "unknown"
        return cls.webhook_event(event_type, {
            "id": refund.id,
            "object": "refund",
            "amount": refund.amount,
            "currency": refund.currency.lower(),
            "payment_intent": refund.payment_intent,
            "status": refund.status.value,
            "failure_reason": failure_reason,
            "created": int(time.time()),
        })

    @staticmethod
    def webhook_event(event_type: str, data_object: dict[str, Any]) -> dict[str, Any]:
        """The body of a webhook Stripe would send about `data_object`: a v1
        snapshot event (https://docs.stripe.com/api/events/object)."""
        return {
            "id": f"evt_{uuid.uuid4().hex[:24]}",
            "object": "event",
            "type": event_type,
            "created": int(time.time()),
            "livemode": False,
            "data": {"object": data_object},
        }

    # -- Webhooks --------------------------------------------------------

    @staticmethod
    def sign_payload(payload: bytes, secret: str, timestamp: int | None = None) -> str:
        """
        Builds a Stripe-Signature header value the same way the real Stripe
        API does: HMAC-SHA256 over "{timestamp}.{payload}", formatted as
        "t={timestamp},v1={signature}". Used by tests to build a validly
        signed mock webhook request body.
        """
        ts = timestamp if timestamp is not None else int(time.time())
        signed_payload = f"{ts}.".encode() + payload
        signature = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
        return f"t={ts},v1={signature}"

    def construct_webhook_event(
        self,
        payload: bytes,
        sig_header: str | None,
        webhook_secret: str,
        tolerance_seconds: int = DEFAULT_WEBHOOK_TOLERANCE_SECONDS,
    ) -> WebhookEventData:
        if not sig_header:
            raise SignatureVerificationError("Missing Stripe-Signature header")
        if not webhook_secret:
            # An HMAC with an empty key is one anybody can compute: with
            # STRIPE_WEBHOOK_SECRET left empty, the mock used to accept any
            # event "signed" with "". Stripe's library refuses to verify
            # without a secret; so does the mock.
            raise SignatureVerificationError("No webhook secret configured", sig_header)
        if not sig_header.isascii():
            # Anyone can send this (Starlette decodes header bytes as
            # latin-1), and hmac.compare_digest below raises TypeError on
            # text that is not ASCII: the webhook answered 500, not 400.
            raise SignatureVerificationError("Malformed Stripe-Signature header", sig_header)

        # Every v1 signature is kept, not just the first: while a webhook
        # secret is being rolled, Stripe signs each event with the old and
        # the new secret and sends both, and one matching is enough (as in
        # stripe.WebhookSignature.verify_header). Only the first used to be
        # checked, so a valid event whose matching signature came second
        # was refused. Nothing is stripped, as in the library: a header with
        # spaces in it is not one Stripe sent, and the mock used to accept it.
        timestamp_raw: str | None = None
        signatures = []
        for item in sig_header.split(","):
            if "=" not in item:
                continue
            key, _, value = item.partition("=")
            if key == "t" and timestamp_raw is None:
                timestamp_raw = value
            elif key == "v1" and value:
                signatures.append(value)

        if not timestamp_raw or not signatures:
            raise SignatureVerificationError(
                "Unable to extract timestamp and signature from header", sig_header
            )

        try:
            timestamp = int(timestamp_raw)
        except ValueError:
            raise SignatureVerificationError("Invalid timestamp in signature header", sig_header) from None

        expected = self.sign_payload(payload, webhook_secret, timestamp=timestamp).split(
            ",v1="
        )[1]
        if not any(hmac.compare_digest(expected, signature) for signature in signatures):
            raise SignatureVerificationError(
                "Signature does not match the expected value for this payload", sig_header
            )

        if abs(time.time() - timestamp) > tolerance_seconds:
            # Defends against replay attacks: an old, previously-valid,
            # captured request being resubmitted long after the fact.
            raise SignatureVerificationError(
                "Timestamp outside the tolerance zone", sig_header
            )

        return webhook_event_from_payload(payload, sig_header, timestamp)
