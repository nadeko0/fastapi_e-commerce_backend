"""What each email says: recipient, subject and the values that come from the
settings, the request or the order. Every message is built by its public
send_* function and the real template; only the email provider (and, for the
timestamps, the clock) is replaced."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services import email as email_module
from app.services.email import messages

NOW = datetime(2026, 3, 4, 5, 6, 7, tzinfo=UTC)
NOW_TEXT = "2026-03-04 05:06:07 UTC"


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    class Capture:
        def send(self, to_email, subject, html_content):
            sent.append((to_email, subject, html_content))
            return True

    monkeypatch.setattr(email_module, "get_email_provider", Capture)
    monkeypatch.setattr(messages, "utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "PROJECT_NAME", "Acme Shop")
    monkeypatch.setattr(settings, "DPO_NAME", "Dana Officer")
    monkeypatch.setattr(settings, "DPO_EMAIL", "dpo@acme.example")
    monkeypatch.setattr(settings, "COMPANY_ADDRESS", "1 Main Street, Bratislava")
    monkeypatch.setattr(settings, "EMAIL_VERIFICATION_TOKEN_EXPIRE_HOURS", 37)
    monkeypatch.setattr(settings, "PASSWORD_RESET_TOKEN_EXPIRE_MINUTES", 23)
    monkeypatch.setattr(settings, "DATA_DELETION_GRACE_PERIOD_DAYS", 3)
    return sent


def _one(outbox):
    (message,) = outbox
    return message


def _dpo_block(html):
    assert "Contact our DPO at dpo@acme.example" in html
    assert "Best regards,<br>Acme Shop</p>" in html
    assert "Data Protection Officer: Dana Officer" in html
    assert "<p>1 Main Street, Bratislava</p>" in html


def test_welcome_email_names_the_project_the_expiry_and_a_default_recipient(outbox):
    assert email_module.send_welcome_email("a@example.com", None, "tok")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Welcome to Acme Shop! Please Verify Your Email"
    assert "<h2>Welcome to Acme Shop!</h2>" in html
    assert "Dear customer," in html
    assert "This link will expire in 37 hours." in html
    assert "The Acme Shop Team" in html


def test_welcome_email_greets_the_given_name(outbox):
    email_module.send_welcome_email("a@example.com", "Ann", "tok")

    assert "Dear Ann," in _one(outbox)[2]


def test_account_exists_email_names_the_project(outbox):
    assert email_module.send_account_exists_email("a@example.com")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "You already have an account at Acme Shop"
    assert "tried to register at Acme Shop" in html
    assert "The Acme Shop Team" in html


def test_email_verification_names_the_project_and_the_expiry(outbox):
    assert email_module.send_email_verification("a@example.com", "tok")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Verify Your Email Address"
    assert "This link will expire in 37 hours." in html
    assert "The Acme Shop Team" in html


def test_password_reset_names_the_project_and_the_expiry(outbox):
    assert email_module.send_password_reset_email("a@example.com", "tok")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Password Reset Request"
    assert "This link will expire in 23 minutes." in html
    assert "The Acme Shop Team" in html


def test_gdpr_deletion_confirmation_carries_the_request_the_time_and_the_dpo(outbox):
    assert email_module.send_gdpr_deletion_confirmation("a@example.com", "deletion_9_1")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Your Data Deletion Request Has Been Scheduled"
    assert "Request ID: deletion_9_1" in html
    assert f"Requested at: {NOW_TEXT}" in html
    # The grace period, then the nightly task that erases.
    assert "Expected to be completed by: 2026-03-08 05:06:07 UTC" in html
    # The address stays taken until the account is anonymised.
    assert "at any time" not in html
    assert "once the deletion is completed; we will email you then" in html
    _dpo_block(html)


def test_gdpr_deletion_completed_carries_the_time_and_the_dpo(outbox):
    assert email_module.send_gdpr_deletion_completed("a@example.com")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Your Personal Data Has Been Deleted"
    assert f"Completed at: {NOW_TEXT}" in html
    _dpo_block(html)


def test_gdpr_export_ready_carries_the_expiry_and_the_dpo(outbox):
    expires_at = datetime(2026, 3, 5, 10, 11, 12, tzinfo=UTC)

    assert email_module.send_gdpr_export_ready("a@example.com", "export_1", expires_at)

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Your personal data export is ready"
    assert "available until 2026-03-05 10:11:12 UTC, after" in html
    _dpo_block(html)


def test_gdpr_deletion_request_is_acknowledged_under_article_17(outbox):
    assert email_module.send_gdpr_request_received("a@example.com", "deletion", "req_7")

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "GDPR Deletion Request Received"
    assert "<h2>GDPR Request Received (Article 17)</h2>" in html
    assert "request for data deletion." in html
    assert "Request Type: deletion</li>" in html
    assert "Request ID: req_7" in html
    assert f"Received at: {NOW_TEXT}" in html
    _dpo_block(html)


def test_gdpr_export_request_is_acknowledged_under_article_15(outbox):
    assert email_module.send_gdpr_request_received("a@example.com", "export", "req_8")

    to_email, subject, html = _one(outbox)
    assert subject == "GDPR Export Request Received"
    assert "<h2>GDPR Request Received (Article 15)</h2>" in html
    assert "request for data export." in html
    assert "Request Type: export</li>" in html
    assert "Request ID: req_8" in html
    assert f"Received at: {NOW_TEXT}" in html
    _dpo_block(html)


def test_low_stock_alert_has_its_subject_and_the_time(outbox):
    products = [SimpleNamespace(name="Widget", stock_quantity=2)]

    assert email_module.send_low_stock_alert_email("admin@example.com", products)

    to_email, subject, html = _one(outbox)
    assert to_email == "admin@example.com"
    assert subject == "Low Stock Alert"
    assert f"Generated at: {NOW_TEXT}" in html


def _order(status):
    return SimpleNamespace(
        id=42,
        status=status,
        total_amount="12.50",
        currency="EUR",
        created_at=NOW,
        items=[SimpleNamespace(product_name="Widget", variant_sku=None, quantity=1, price_at_time="12.50")],
    )


def test_order_received_says_awaiting_payment(outbox):
    assert email_module.send_order_received_email("a@example.com", _order(SimpleNamespace(value="new")))

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Order #42 received - awaiting payment"
    assert "<h2>Order #42 received</h2>" in html
    assert ("We have your order. It is confirmed once the payment succeeds; "
            "an order that is not paid in time is cancelled.") in html
    assert "Order Status:" not in html


def test_payment_received_confirms_the_order(outbox):
    assert email_module.send_payment_received_email("a@example.com", _order("confirmed"))

    to_email, subject, html = _one(outbox)
    assert to_email == "a@example.com"
    assert subject == "Payment received - order #42 confirmed"
    assert "<h2>Payment received</h2>" in html
    assert ("Your payment for order #42 was received and the order is confirmed."
            in html)


@pytest.mark.parametrize("send", ["send_order_received_email", "send_payment_received_email"])
def test_two_variants_of_a_product_are_told_apart_by_their_sku(outbox, send):
    order = _order("confirmed")
    order.items = [
        SimpleNamespace(product_name="Widget", variant_sku=sku, quantity=1, price_at_time="12.50")
        for sku in ("W-RED", "W-BLUE", None)
    ]

    assert getattr(email_module, send)("a@example.com", order)

    html = _one(outbox)[2]
    for name in ("Widget (W-RED)", "Widget (W-BLUE)", "Widget"):
        assert f"<td>{name}</td>" in html


def test_order_status_update_names_the_order_and_unwraps_an_enum_status(outbox):
    assert email_module.send_order_status_update_email("a@example.com", _order(SimpleNamespace(value="shipped")))

    to_email, subject, html = _one(outbox)
    assert subject == "Order Status Update - #42"
    assert "Your order #42 has been updated." in html
    assert "<strong>shipped</strong>" in html


def test_order_cancellation_names_the_order(outbox):
    assert email_module.send_order_cancellation_email("a@example.com", _order("cancelled"))

    to_email, subject, html = _one(outbox)
    assert subject == "Order Cancellation - #42"
    assert "Your order #42 has been cancelled." in html
