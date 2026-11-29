"""Stripe test card catalog for the in-process mock provider.

Matches the test PaymentMethods documented at https://docs.stripe.com/testing,
plus mock ConfirmationToken aliases (`ctoken_card_*`) mirroring those `pm_card_*`
cards. Real Stripe creates `ctoken_...` tokens client-side via Stripe.js or
`POST /v1/test_helpers/confirmation_tokens`
(https://docs.stripe.com/api/confirmation_tokens).
"""

from app.services.payment.types import RefundStatus

# The tokens tests use most, named after Stripe's test cards (see the tables
# below for all of them). Stripe's generic decline card is
# pm_card_visa_chargeDeclined; the mock used to know only
# pm_card_chargeDeclined, which is not a Stripe test card, and charged
# Stripe's own decline card successfully.
TOKEN_DECLINE = "pm_card_visa_chargeDeclined"
TOKEN_REQUIRES_ACTION = "pm_card_authenticationRequired"
TOKEN_SUCCESS_DEFAULT = "pm_card_visa"
TOKEN_PENDING_REFUND = "pm_card_pendingRefund"
TOKEN_REFUND_FAIL = "pm_card_refundFail"

# Mock ConfirmationToken equivalents of the pm_card_* test cards above.
CTOKEN_DECLINE = "ctoken_card_visa_chargeDeclined"
CTOKEN_REQUIRES_ACTION = "ctoken_card_authenticationRequired"
CTOKEN_SUCCESS_DEFAULT = "ctoken_card_visa"


def _resolve_confirmation_token(confirmation_token: str) -> str:
    """Map ctoken_card_* mock ConfirmationTokens to their pm_card_* test cards."""
    if confirmation_token.startswith("ctoken_card_"):
        return "pm_card_" + confirmation_token.removeprefix("ctoken_card_")
    return confirmation_token


# -- Stripe's test PaymentMethods -----------------------------------------------
#
# The mock answers the test PaymentMethods of https://docs.stripe.com/testing
# (read in October 2026) the way that page says Stripe does, keyed by the same
# pm_ ids, so a test reads like Stripe's guide. Error codes, decline codes and
# statuses are the guide's; the messages are the mock's own wording.

# Cards whose charge succeeds without asking for anything ("Cards by brand",
# co-branded, "Cards by country", the 3D Secure "Supported" and "Not
# supported" rows, and the asynchronous-refund cards). Any token not named in
# the tables below behaves the same - a PaymentMethod id from Stripe.js in
# test mode too - so this set is the documented list, not a gate.
SUCCEEDING_TOKENS = frozenset({
    "pm_card_visa", "pm_card_visa_debit", "pm_card_mastercard", "pm_card_mastercard_debit",
    "pm_card_mastercard_prepaid", "pm_card_amex", "pm_card_discover", "pm_card_diners",
    "pm_card_jcb", "pm_card_unionpay", "pm_card_visa_cartesBancaires",
    "pm_card_mastercard_cartesBancaires", "pm_card_visa_debit_eftposAuCoBranded",
    "pm_card_mastercard_debit_eftposAuCoBranded",
    "pm_card_us", "pm_card_ar", "pm_card_br", "pm_card_ca", "pm_card_cl", "pm_card_co",
    "pm_card_cr", "pm_card_ec", "pm_card_mx", "pm_card_pa", "pm_card_py", "pm_card_pe",
    "pm_card_uy", "pm_card_ae", "pm_card_ae_mastercard", "pm_card_at", "pm_card_be",
    "pm_card_bg", "pm_card_by", "pm_card_hr", "pm_card_cy", "pm_card_cz", "pm_card_dk",
    "pm_card_ee", "pm_card_fi", "pm_card_fr", "pm_card_de", "pm_card_gi", "pm_card_gr",
    "pm_card_hu", "pm_card_ie", "pm_card_it", "pm_card_lv", "pm_card_li", "pm_card_lt",
    "pm_card_lu", "pm_card_mt", "pm_card_nl", "pm_card_no", "pm_card_pl", "pm_card_pt",
    "pm_card_ro", "pm_card_si", "pm_card_sk", "pm_card_es", "pm_card_se", "pm_card_ch",
    "pm_card_gb", "pm_card_gb_debit", "pm_card_gb_mastercard", "pm_card_au", "pm_card_cn",
    "pm_card_hk", "pm_card_in", "pm_card_jp", "pm_card_my", "pm_card_nz", "pm_card_sg",
    "pm_card_tw", "pm_card_th_credit", "pm_card_th_debit",
    "pm_card_threeDSecureOptional", "pm_card_amex_threeDSecureNotSupported",
    "pm_card_pendingRefund", "pm_card_refundFail",
})

_DECLINED = "Your card was declined."

# Cards whose confirmation is declined: token -> (error code, decline code,
# message). "Declined payments" table; decline code None where the guide
# gives none.
DECLINING_TOKENS: dict[str, tuple[str, str | None, str]] = {
    "pm_card_visa_chargeDeclined": ("card_declined", "generic_decline", _DECLINED),
    "pm_card_visa_chargeDeclinedInsufficientFunds": (
        "card_declined", "insufficient_funds", "Your card has insufficient funds."),
    "pm_card_visa_chargeDeclinedLostCard": ("card_declined", "lost_card", _DECLINED),
    "pm_card_visa_chargeDeclinedStolenCard": ("card_declined", "stolen_card", _DECLINED),
    "pm_card_chargeDeclinedExpiredCard": ("expired_card", None, "Your card has expired."),
    "pm_card_chargeDeclinedIncorrectCvc": (
        "incorrect_cvc", None, "Your card's security code is incorrect."),
    "pm_card_chargeDeclinedProcessingError": (
        "processing_error", None, "An error occurred while processing your card."),
    "pm_card_visa_chargeDeclinedVelocityLimitExceeded": (
        "card_declined", "card_velocity_exceeded", _DECLINED),
    # "Blocked payments return card errors with an error code of fraud"
    # (Fraud prevention). Stripe's error-code list has no "fraud"; its
    # decline-code list has "fraudulent" ("declined because Stripe suspects
    # that it's fraudulent"), which is what the mock answers, under the
    # card_declined code every decline carries.
    "pm_card_radarBlock": ("card_declined", "fraudulent", _DECLINED),
    # 3D Secure "Required | Error": the 3D Secure lookup fails and "payments
    # are declined with a card_declined failure code" - at confirmation,
    # before any authentication.
    "pm_card_threeDSecureRequiredProcessingError": (
        "card_declined", "processing_error", _DECLINED),
    # Not a Stripe test card (Stripe's generic decline is
    # pm_card_visa_chargeDeclined, above): this mock's own decline token
    # before it followed the guide, kept so callers written against it still
    # get a decline. Against Stripe it does not exist.
    "pm_card_chargeDeclined": ("card_declined", "generic_decline", _DECLINED),
}

# Cards that need 3D Secure: confirming returns requires_action; once the
# customer has authenticated (a second confirm, in the mock) the payment
# succeeds (None) or is declined with the given (code, decline code,
# message). "3D Secure" table and "Always authenticate".
AUTHENTICATING_TOKENS: dict[str, tuple[str, str | None, str] | None] = {
    "pm_card_authenticationRequired": None,
    "pm_card_threeDSecure2Required": None,
    # "declined with a card_declined failure code after authentication";
    # generic_decline as the decline code, the guide giving none.
    "pm_card_threeDSecureRequiredChargeDeclined": ("card_declined", "generic_decline", _DECLINED),
}

# Asynchronous refunds: token -> (status a refund starts in, status it ends
# in "some time later", the event Stripe sends then). "Refunds" table.
ASYNC_REFUND_TOKENS: dict[str | None, tuple[RefundStatus, RefundStatus, str]] = {
    "pm_card_pendingRefund": (RefundStatus.PENDING, RefundStatus.SUCCEEDED, "refund.updated"),
    "pm_card_refundFail": (RefundStatus.SUCCEEDED, RefundStatus.FAILED, "refund.failed"),
}
