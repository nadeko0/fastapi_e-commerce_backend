"""
An in-process stand-in for api.stripe.com, for the contract tests in
test_payment_provider_contract.py: it replaces the handful of `stripe` SDK
calls LiveStripePaymentProvider makes, and answers them the way Stripe's
documentation says Stripe does - wire-format objects (lower-case currency,
string statuses), the SDK's own exception classes, idempotency per key and
parameters. The live adapter's translation of all that is then checked by
the same assertions as the mock provider.

It is written from Stripe's documentation, not from the mock provider: the
test PaymentMethods below are transcribed from https://docs.stripe.com/testing
(the "Declined payments", "3D Secure" and "Refunds" tables), the
idempotency rules from https://docs.stripe.com/api/idempotent_requests, the
amount limits from https://docs.stripe.com/currencies, the Refund object
from https://docs.stripe.com/api/refunds/object. Where the documentation
gives an error class but no error code, the code is left out (None), and
the contract tests assert only what is documented.
"""
import contextlib
import copy
import time
import uuid
from typing import Any

import stripe

# -- docs.stripe.com/testing --------------------------------------------------

# "Simulate a declined payment": PaymentMethod -> (error code, decline code).
DECLINES: dict[str, tuple[str, str | None]] = {
    "pm_card_visa_chargeDeclined": ("card_declined", "generic_decline"),
    "pm_card_visa_chargeDeclinedInsufficientFunds": ("card_declined", "insufficient_funds"),
    "pm_card_visa_chargeDeclinedLostCard": ("card_declined", "lost_card"),
    "pm_card_visa_chargeDeclinedStolenCard": ("card_declined", "stolen_card"),
    "pm_card_chargeDeclinedExpiredCard": ("expired_card", None),
    "pm_card_chargeDeclinedIncorrectCvc": ("incorrect_cvc", None),
    "pm_card_chargeDeclinedProcessingError": ("processing_error", None),
    "pm_card_visa_chargeDeclinedVelocityLimitExceeded": ("card_declined", "card_velocity_exceeded"),
    # "Blocked payments return card errors" (Fraud prevention table). The
    # guide words the code as "fraud", which its error-code list does not
    # have; its decline-code list has "fraudulent". See stripe_provider.py.
    "pm_card_radarBlock": ("card_declined", "fraudulent"),
    # 3D Secure "Required | Error": the 3D Secure lookup fails, the payment
    # is declined with card_declined.
    "pm_card_threeDSecureRequiredProcessingError": ("card_declined", "processing_error"),
}

# 3D Secure "Required" rows and "Always authenticate": confirming asks for
# authentication; once the customer has authenticated, the payment succeeds
# (None) or is declined with the given codes.
AUTHENTICATION_REQUIRED: dict[str, tuple[str, str | None] | None] = {
    "pm_card_authenticationRequired": None,
    "pm_card_threeDSecure2Required": None,
    "pm_card_threeDSecureRequiredChargeDeclined": ("card_declined", "generic_decline"),
}

# Cards and the 3D Secure "Supported"/"Not supported" rows: the charge
# succeeds without asking for anything.
SUCCEEDING = (
    "pm_card_visa", "pm_card_visa_debit", "pm_card_mastercard", "pm_card_mastercard_debit",
    "pm_card_mastercard_prepaid", "pm_card_amex", "pm_card_discover", "pm_card_diners",
    "pm_card_jcb", "pm_card_unionpay", "pm_card_us", "pm_card_de", "pm_card_gb",
    "pm_card_fr", "pm_card_pl", "pm_card_hu", "pm_card_jp", "pm_card_tw",
    "pm_card_threeDSecureOptional", "pm_card_amex_threeDSecureNotSupported",
    "pm_card_pendingRefund", "pm_card_refundFail",
)

# "Asynchronous refund" rows: the refund's first status, then the status it
# moves to "some time later" and the event Stripe sends for that.
ASYNC_REFUNDS = {
    "pm_card_pendingRefund": ("pending", "succeeded", "refund.updated"),
    "pm_card_refundFail": ("succeeded", "failed", "refund.failed"),
}

# -- docs.stripe.com/currencies -------------------------------------------------

# "Minimum charge amount by currency", in minor units, for the currencies
# the tests use. A charge below it is refused.
MINIMUM_CHARGE = {"usd": 50, "eur": 50, "gbp": 30, "pln": 200, "huf": 17500}
# "Card payments": up to 12 digits.
MAXIMUM_CARD_CHARGE = 999_999_999_999
# The currencies the tests charge in; all are on Stripe's presentment list.
CURRENCIES = {"usd", "eur", "gbp", "pln", "huf", "twd", "jpy"}


class _Obj:
    """What the adapter sees of a stripe.StripeObject: it only calls to_dict()."""

    def __init__(self, values: dict[str, Any]):
        self._values = copy.deepcopy(values)

    def to_dict(self) -> dict[str, Any]:
        return copy.deepcopy(self._values)


def _invalid(message, param=None, code=None):
    return stripe.InvalidRequestError(message, param, code=code)


def _card_error(code, decline_code, message="Your card was declined.", payment_intent=None):
    error: dict[str, Any] = {
        "type": "card_error", "message": message, "code": code,
        "decline_code": decline_code,
    }
    if payment_intent is not None:
        error["payment_intent"] = copy.deepcopy(payment_intent)
    return stripe.CardError(
        message, None, code,
        json_body={"error": error},
    )


class FakeStripeAPI:
    def __init__(self, api_key: str):
        self.api_key = api_key
        self.offline = False
        self.intents: dict[str, dict[str, Any]] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.refunds: dict[str, dict[str, Any]] = {}
        # idempotency key -> (endpoint, parameters, ("ok", response) | ("error", exception))
        self.saved: dict[str, tuple[str, dict[str, Any], tuple[str, Any]]] = {}

    def install(self, monkeypatch) -> None:
        self.patch(monkeypatch, stripe.PaymentIntentService, "create", self.payment_intent_create)
        self.patch(monkeypatch, stripe.PaymentIntentService, "confirm", self.payment_intent_confirm)
        self.patch(monkeypatch, stripe.PaymentIntentService, "retrieve",
                   self.payment_intent_retrieve)
        self.patch(monkeypatch, stripe.PaymentIntentService, "cancel", self.payment_intent_cancel)
        self.patch(monkeypatch, stripe.RefundService, "create", self.refund_create)
        self.patch(monkeypatch, stripe.checkout.SessionService, "create", self.session_create)
        self.patch(monkeypatch, stripe.checkout.SessionService, "retrieve", self.session_retrieve)
        self.patch(monkeypatch, stripe.checkout.SessionService, "expire", self.session_expire)

    def patch(self, monkeypatch, service_class, name, handler) -> None:
        """Replace one StripeClient service method. The stub is a plain
        function, so it is handed the service it was called on: that is how
        every call is checked to carry the provider's key (the one the
        StripeClient was built with)."""
        def stub(service, *args, **kwargs):
            assert service._requestor._options.api_key == self.api_key, (
                "every call carries the provider's key"
            )
            return handler(*args, **kwargs)
        monkeypatch.setattr(service_class, name, stub)

    # -- plumbing ------------------------------------------------------------

    def _request(
        self, params: dict[str, Any] | None, options: dict[str, Any] | None
    ) -> tuple[str | None, dict[str, Any]]:
        if self.offline:
            raise stripe.APIConnectionError("Could not connect to Stripe")
        options = dict(options or {})
        key = options.pop("idempotency_key", None)
        assert not options, f"unexpected request options: {options}"
        return key, dict(params or {})

    def _idempotent(self, endpoint, key, params, execute):
        """Run `execute` once per idempotency key: a retry with the same
        parameters gets the saved response back, error included; the same key
        with other parameters, or on another endpoint, is an IdempotencyError.
        Only called once the parameters passed validation: a request refused
        at validation saves nothing (docs: "we don't save the idempotent
        result because no API endpoint initiates the execution")."""
        if key is not None and key in self.saved:
            saved_endpoint, saved_params, (kind, outcome) = self.saved[key]
            if (saved_endpoint, saved_params) != (endpoint, params):
                raise stripe.IdempotencyError(
                    "Keys for idempotent requests can only be used with the same "
                    "parameters they were first used with."
                )
            if kind == "error":
                raise outcome
            return _Obj(outcome)
        try:
            response = execute()
        except stripe.StripeError as error:
            if key is not None:
                self.saved[key] = (endpoint, params, ("error", error))
            raise
        if key is not None:
            self.saved[key] = (endpoint, params, ("ok", copy.deepcopy(response)))
        return _Obj(response)

    @staticmethod
    def _require_amount(amount, param="amount"):
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise _invalid("Invalid positive integer", param, "parameter_invalid_integer")

    def _require_chargeable(self, amount, currency, param="amount"):
        self._require_amount(amount, param)
        if not isinstance(currency, str) or currency.lower() not in CURRENCIES:
            raise _invalid(f"Invalid currency: {currency}", "currency")
        if amount > MAXIMUM_CARD_CHARGE:
            raise _invalid("Amount must be no more than the maximum", param, "amount_too_large")
        if amount < MINIMUM_CHARGE.get(currency.lower(), 1):
            raise _invalid("Amount must be at least the minimum", param, "amount_too_small")

    def _intent(self, intent_id):
        if intent_id not in self.intents:
            raise _invalid(f"No such payment_intent: '{intent_id}'", "intent", "resource_missing")
        return self.intents[intent_id]

    def _session(self, session_id):
        if session_id not in self.sessions:
            raise _invalid(f"No such checkout.session: '{session_id}'", "session",
                           "resource_missing")
        return self.sessions[session_id]

    # -- PaymentIntent -----------------------------------------------------

    def _confirm_intent_dict(self, intent: dict[str, Any], return_url: str | None) -> dict[str, Any]:
        token = intent["payment_method"]
        if token is None:
            raise _invalid(
                "You cannot confirm this PaymentIntent because it's missing a payment method",
                None,
                "payment_intent_unexpected_state",
            )
        if token in DECLINES:
            self._decline(intent, *DECLINES[token])
        if token in AUTHENTICATION_REQUIRED:
            if not return_url:
                raise _invalid(
                    "You must provide a `return_url` when confirming a PaymentIntent with redirect",
                    "return_url",
                    "parameter_missing",
                )
            intent["status"] = "requires_action"
            intent["next_action"] = {
                "type": "redirect_to_url",
                "redirect_to_url": {
                    "url": f"https://hooks.stripe.test/authenticate/{intent['id']}",
                    "return_url": return_url,
                },
            }
            return intent
        self._succeed(intent)
        return intent

    def payment_intent_create(self, params, options=None):
        key, params = self._request(params, options)
        assert params.pop("allowed_payment_method_types") == ["card"]
        self._require_chargeable(params.get("amount"), params.get("currency"))
        confirm = bool(params.get("confirm", False))
        if params.get("return_url") is not None and not confirm:
            raise _invalid("return_url can only be used with confirm=true", "return_url", "parameter_invalid")
        if params.get("confirmation_token") is not None and not confirm:
            raise _invalid(
                "confirmation_token can only be used with confirm=true",
                "confirmation_token",
                "parameter_invalid",
            )
        if confirm and not params.get("payment_method") and not params.get("confirmation_token"):
            raise _invalid(
                "You cannot confirm this PaymentIntent because it's missing a payment method",
                None,
                "payment_intent_unexpected_state",
            )

        def execute():
            pm = params.get("payment_method")
            ct = params.get("confirmation_token")
            if pm is None and ct is not None:
                pm = "pm_card_" + ct.removeprefix("ctoken_card_") if ct.startswith("ctoken_card_") else ct
            intent_id = f"pi_{uuid.uuid4().hex[:24]}"
            intent = {
                "id": intent_id, "object": "payment_intent",
                "amount": params["amount"], "amount_received": 0,
                "currency": params["currency"].lower(),
                "status": ("requires_confirmation" if pm else "requires_payment_method"),
                "client_secret": f"{intent_id}_secret_{uuid.uuid4().hex[:24]}",
                "payment_method": pm,
                "metadata": dict(params.get("metadata") or {}),
                "last_payment_error": None, "next_action": None,
            }
            self.intents[intent_id] = intent
            if confirm:
                return self._confirm_intent_dict(intent, params.get("return_url"))
            return intent

        return self._idempotent("payment_intents.create", key, params, execute)

    def payment_intent_confirm(self, intent_id, params=None, options=None):
        key, params = self._request(params, options)

        def execute():
            intent = self._intent(intent_id)
            if intent["status"] not in ("requires_confirmation", "requires_payment_method",
                                        "requires_action"):
                raise _invalid(
                    "This PaymentIntent's status does not allow it to be confirmed",
                    None, "payment_intent_unexpected_state",
                )
            if intent["status"] == "requires_action":
                # The customer has not authenticated yet: still waiting.
                return intent
            return self._confirm_intent_dict(intent, params["return_url"])

        return self._idempotent(f"payment_intents.confirm:{intent_id}", key, params, execute)

    def payment_intent_retrieve(self, intent_id, params=None, options=None):
        self._request(params, options)
        return _Obj(self._intent(intent_id))

    def payment_intent_cancel(self, intent_id, params=None, options=None):
        self._request(params, options)
        intent = self._intent(intent_id)
        if intent["status"] in ("succeeded", "canceled"):
            raise _invalid(
                f"You cannot cancel this PaymentIntent because it has a status of {intent['status']}.",
                None, "payment_intent_unexpected_state",
            )
        intent["status"] = "canceled"
        return _Obj(intent)

    def authenticate(self, intent_id) -> None:
        """The customer completes 3D Secure on the page next_action sent
        them to; Stripe then finishes the payment on its own."""
        intent = self.intents[intent_id]
        assert intent["status"] == "requires_action"
        intent["next_action"] = None
        outcome = AUTHENTICATION_REQUIRED[intent["payment_method"]]
        if outcome is None:
            self._succeed(intent)
        else:
            # A decline is reported to the integration by webhook, not by a call.
            with contextlib.suppress(stripe.CardError):
                self._decline(intent, *outcome)

    @staticmethod
    def _succeed(intent):
        intent["status"] = "succeeded"
        intent["amount_received"] = intent["amount"]
        intent["amount_refunded"] = 0

    @staticmethod
    def _decline(intent, code, decline_code):
        intent["status"] = "requires_payment_method"
        intent["last_payment_error"] = {"type": "card_error", "code": code,
                                        "decline_code": decline_code}
        raise _card_error(code, decline_code, payment_intent=intent)

    # -- Refund --------------------------------------------------------------

    def refund_create(self, params, options=None):
        key, params = self._request(params, options)
        if "amount" in params:
            self._require_amount(params["amount"])

        def execute():
            intent = self._intent(params["payment_intent"])
            if intent["status"] != "succeeded":
                raise _invalid("This PaymentIntent does not have a successful charge to refund.")
            remaining = intent["amount_received"] - intent["amount_refunded"]
            if remaining == 0:
                raise _invalid("Charge has already been refunded.", None,
                               "charge_already_refunded")
            amount = params.get("amount", remaining)
            if amount > remaining:
                raise _invalid("Refund amount is greater than the unrefunded amount.", "amount")
            first_status = ASYNC_REFUNDS.get(intent["payment_method"], ("succeeded",))[0]
            intent["amount_refunded"] += amount
            refund = {
                "id": f"re_{uuid.uuid4().hex[:24]}", "object": "refund", "amount": amount,
                "currency": intent["currency"], "payment_intent": intent["id"],
                "status": first_status, "failure_reason": None,
                "created": int(time.time()), "metadata": {},
            }
            self.refunds[refund["id"]] = refund
            return refund

        return self._idempotent("refunds.create", key, params, execute)

    def settle_refund(self, refund_id) -> dict[str, Any]:
        """'Some time later': the asynchronous refund reaches its final
        status, and the event Stripe sends for it is returned."""
        refund = self.refunds[refund_id]
        intent = self.intents[refund["payment_intent"]]
        _, final_status, event_type = ASYNC_REFUNDS[intent["payment_method"]]
        refund["status"] = final_status
        if final_status == "failed":
            refund["failure_reason"] = "unknown"
            intent["amount_refunded"] -= refund["amount"]
        return {"id": f"evt_{uuid.uuid4().hex[:24]}", "object": "event", "type": event_type,
                "created": int(time.time()), "data": {"object": copy.deepcopy(refund)}}

    # -- Checkout Session ------------------------------------------------------

    def session_create(self, params, options=None):
        key, params = self._request(params, options)
        for url_param in ("success_url", "cancel_url"):
            if not params.get(url_param):
                raise _invalid(f"Missing required param: {url_param}.", url_param,
                               "parameter_missing")
        expires_at = params.get("expires_at")
        if expires_at is not None and not time.time() + 1800 <= expires_at <= time.time() + 86400:
            raise _invalid("The `expires_at` timestamp must be between 30 minutes and 24 hours "
                           "from Checkout Session creation.", "expires_at", "parameter_invalid")
        (line,) = params["line_items"]
        price = line["price_data"]
        self._require_chargeable(price["unit_amount"], price["currency"],
                                 "line_items[0][price_data][unit_amount]")

        def execute():
            session_id = f"cs_test_{uuid.uuid4().hex}"
            session = {
                "id": session_id, "object": "checkout.session",
                "url": f"https://checkout.stripe.test/c/pay/{session_id}",
                "status": "open", "payment_status": "unpaid",
                "amount_total": price["unit_amount"] * line["quantity"],
                "currency": price["currency"].lower(), "payment_intent": None,
                "metadata": dict(params.get("metadata") or {}),
            }
            self.sessions[session_id] = session
            return session

        return self._idempotent("checkout.sessions.create", key, params, execute)

    def session_retrieve(self, session_id, params=None, options=None):
        self._request(params, options)
        return _Obj(self._session(session_id))

    def session_expire(self, session_id, params=None, options=None):
        self._request(params, options)
        session = self._session(session_id)
        if session["status"] != "open":
            raise _invalid("Only Checkout Sessions with a status of open can be expired.")
        session["status"] = "expired"
        return _Obj(session)
