import logging
import ssl
from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.core.clock import utc_now
from app.core.config import settings
from app.services import email as email_module
from app.services.email import smtp_provider as smtp_provider_module
from app.services.email.base import mask_email
from app.services.email.logging_provider import LoggingEmailProvider
from app.services.email.smtp_provider import SmtpEmailProvider


def _no_real_smtp(monkeypatch):
    # None of these tests should touch the network - get_email_provider() is
    # the single choke point every send_*_email function goes through,
    # so short-circuit it with a fake provider and record what it was
    # called with.
    calls = []

    class _FakeProvider:
        def send(self, to_email, subject, html_content):
            calls.append((to_email, subject, html_content))
            return True

    monkeypatch.setattr(email_module, "get_email_provider", _FakeProvider)
    return calls


def _order_item(product_name="Widget", quantity=2, price_at_time="9.99"):
    return SimpleNamespace(
        product_name=product_name, variant_sku=None, quantity=quantity, price_at_time=price_at_time
    )


def _order(status="new", with_items=True):
    return SimpleNamespace(
        id=1,
        status=SimpleNamespace(value=status),
        total_amount="19.98",
        currency="USD",  # every Order and OrderResponse carries one
        created_at=utc_now(),
        items=[_order_item()] if with_items else [],
    )


def test_send_order_received_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_order_received_email("buyer@example.com", _order())

    assert result is True
    assert calls[0][0] == "buyer@example.com"
    assert calls[0][1] == "Order #1 received - awaiting payment"
    assert "Widget" in calls[0][2]


def test_send_payment_received_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_payment_received_email("buyer@example.com", _order())

    assert result is True
    assert calls[0][0] == "buyer@example.com"
    assert calls[0][1] == "Payment received - order #1 confirmed"
    assert "Widget" in calls[0][2]


def test_send_order_status_update_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_order_status_update_email(
        "buyer@example.com", _order(status="confirmed")
    )

    assert result is True
    assert "Order Status Update" in calls[0][1]
    assert "confirmed" in calls[0][2]


def test_send_order_received_email_accepts_plain_string_status(monkeypatch):
    """Regression test: the order functions are also handed a raw
    SQLAlchemy Order, whose .status is a plain str rather than an enum
    member."""
    calls = _no_real_smtp(monkeypatch)
    order = _order()
    order.status = "new"  # plain str, as a real Order.status is

    result = email_module.send_order_received_email("buyer@example.com", order)

    assert result is True
    assert "Order #1 received" in calls[0][2]


def test_send_order_status_update_email_accepts_plain_string_status(monkeypatch):
    """Regression test: send_order_status_update_email is type-hinted to
    accept a raw SQLAlchemy Order, but Order.status is a bare String column
    (app/models/order.py), not a SQLAlchemy Enum type -
    a freshly-queried Order's .status is therefore a plain str with no
    .value attribute, unlike OrderResponse.status (the Pydantic model every
    real app/api/v1/orders.py call site actually passes, which does coerce
    it to the OrderStatus enum). `order.status.value` used to raise
    AttributeError whenever this function was handed a real Order - which
    app/tasks.py's send_order_status_update Celery task does."""
    calls = _no_real_smtp(monkeypatch)
    order = SimpleNamespace(
        id=1,
        status="confirmed",  # plain str, as a real Order.status is
        total_amount="19.98",
        currency="USD",  # every Order and OrderResponse carries one
        created_at=utc_now(),
    )

    result = email_module.send_order_status_update_email("buyer@example.com", order)

    assert result is True
    assert "confirmed" in calls[0][2]


def test_send_order_cancellation_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_order_cancellation_email("buyer@example.com", _order())

    assert result is True
    assert "Order Cancellation" in calls[0][1]


def test_send_low_stock_alert_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)
    products = [SimpleNamespace(name="Widget", stock_quantity=2)]

    result = email_module.send_low_stock_alert_email("admin@example.com", products)

    assert result is True
    assert "Low Stock Alert" in calls[0][1]
    assert "Widget" in calls[0][2]


def test_send_low_stock_alert_email_escapes_html_in_product_names(monkeypatch):
    # A product name is typed by an admin and lands in HTML mail to other admins.
    calls = _no_real_smtp(monkeypatch)
    products = [SimpleNamespace(name="<script>alert(1)</script>", stock_quantity=2)]

    assert email_module.send_low_stock_alert_email("admin@example.com", products) is True

    assert "<script>" not in calls[0][2]
    assert "&lt;script&gt;" in calls[0][2]


def test_send_welcome_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_welcome_email("new.user@example.com", "New User", "tok123")

    assert result is True
    assert "Welcome" in calls[0][1]
    assert "tok123" in calls[0][2]


def test_send_welcome_email_escapes_html_in_full_name(monkeypatch):
    """Regression test: full_name is attacker-controlled (the caller-supplied
    name at registration) and was previously interpolated into the welcome
    email's HTML body unescaped - a name containing markup would be embedded
    verbatim into HTML an email client renders. messages.py now
    html.escape()s it before interpolation."""
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_welcome_email(
        "new.user@example.com", "<img src=x onerror=alert(1)>", "tok123"
    )

    assert result is True
    body = calls[0][2]
    assert "<img src=x onerror=alert(1)>" not in body
    assert "&lt;img src=x onerror=alert(1)&gt;" in body


def test_send_account_exists_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_account_exists_email("owner@example.com")

    assert result is True
    (to_email, subject, body) = calls[0]
    assert to_email == "owner@example.com"
    assert "already have an account" in subject
    assert "No new account was" in body


def test_send_email_verification(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_email_verification("new.user@example.com", "tok123")

    assert result is True
    assert "Verify" in calls[0][1]


def test_send_password_reset_email(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_password_reset_email("user@example.com", "reset-tok")

    assert result is True
    assert "Password Reset" in calls[0][1]
    assert "reset-tok" in calls[0][2]


def test_send_gdpr_export_ready(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_gdpr_export_ready(
        "user@example.com", "export_" + "a" * 32, utc_now() + timedelta(hours=24))

    assert result is True
    assert "export is ready" in calls[0][1]
    assert f"{settings.FRONTEND_URL}/account/data-export/export_{'a' * 32}" in calls[0][2]


def test_send_gdpr_deletion_confirmation(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_gdpr_deletion_confirmation("user@example.com", "deletion_1_123")

    assert result is True
    assert "Scheduled" in calls[0][1]
    assert "deletion_1_123" in calls[0][2]


def test_send_gdpr_request_received_export(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_gdpr_request_received("user@example.com", "export", "req_1")

    assert result is True
    assert "Article 15" in calls[0][2]


def test_send_gdpr_request_received_deletion(monkeypatch):
    calls = _no_real_smtp(monkeypatch)

    result = email_module.send_gdpr_request_received("user@example.com", "deletion", "req_2")

    assert result is True
    assert "Article 17" in calls[0][2]


# -- SmtpEmailProvider --------------------------------------------------


def test_smtp_provider_send_success(monkeypatch):
    sent = {}

    class _FakeServer:
        def __init__(self, *a, **k):
            sent["init_args"] = a
            sent["init_kwargs"] = k

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, *, context=None):
            sent["starttls"] = True
            sent["context"] = context

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, message):
            sent["message"] = message

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _FakeServer)

    provider = SmtpEmailProvider()
    result = provider.send("user@example.com", "subject", "<p>body</p>")

    assert result is True
    assert sent["starttls"] is True
    # The server certificate and host name must be verified.
    assert isinstance(sent["context"], ssl.SSLContext)
    assert sent["context"].verify_mode == ssl.CERT_REQUIRED
    assert sent["context"].check_hostname is True
    assert sent["message"]["To"] == "user@example.com"
    assert sent["message"]["Subject"] == "subject"
    # Regression: smtplib.SMTP(host, port) with no timeout blocks on the OS
    # default socket timeout, which can hang effectively forever against a
    # stalled/unresponsive server - reproduced live against a real SMTP
    # server during manual verification. Must always pass an explicit
    # bounded timeout.
    assert sent["init_kwargs"].get("timeout") == provider.smtp_timeout
    assert sent["init_kwargs"]["timeout"] is not None


def test_smtp_tls_verify_false_accepts_a_self_signed_mail_catcher(monkeypatch):
    seen = {}

    class _FakeServer:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, *, context=None):
            seen["context"] = context

        def login(self, user, password):
            pass

        def send_message(self, message):
            pass

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _FakeServer)
    monkeypatch.setattr(smtp_provider_module.settings, "SMTP_TLS_VERIFY", False)

    assert SmtpEmailProvider().send("user@example.com", "subject", "<p>body</p>") is True
    assert seen["context"].verify_mode == ssl.CERT_NONE
    assert seen["context"].check_hostname is False


def test_smtp_provider_send_returns_false_and_does_not_raise_on_connection_refused(monkeypatch):
    class _BoomSMTP:
        def __init__(self, *a, **k):
            raise OSError("connection refused")

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _BoomSMTP)

    provider = SmtpEmailProvider()
    result = provider.send("user@example.com", "subject", "<p>body</p>")

    assert result is False


def test_smtp_provider_send_returns_false_and_does_not_raise_on_auth_failure(monkeypatch):
    import smtplib as real_smtplib

    class _AuthFailsServer:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def starttls(self, *, context=None):
            pass

        def login(self, user, password):
            raise real_smtplib.SMTPAuthenticationError(535, b"Authentication failed")

        def send_message(self, message):
            raise AssertionError("send_message should not be reached after a failed login")

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _AuthFailsServer)

    provider = SmtpEmailProvider()
    result = provider.send("user@example.com", "subject", "<p>body</p>")

    assert result is False


def test_smtp_provider_send_failure_is_logged_not_printed(monkeypatch, caplog):
    class _BoomSMTP:
        def __init__(self, *a, **k):
            raise OSError("connection refused")

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _BoomSMTP)

    provider = SmtpEmailProvider()
    with caplog.at_level(logging.ERROR, logger="app.services.email.smtp_provider"):
        result = provider.send("user@example.com", "subject", "<p>body</p>")

    assert result is False
    assert any("Failed to send email" in record.message for record in caplog.records)


def test_a_refused_recipient_is_not_written_to_the_log(monkeypatch, caplog):
    # smtplib names the refused address in the exception; a traceback in
    # the log would carry it.
    class _RefusingSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def starttls(self, *, context=None):
            pass

        def login(self, *a):
            pass

        def send_message(self, message):
            raise smtp_provider_module.smtplib.SMTPRecipientsRefused(
                {"jane.doe@example.com": (550, b"no such user")}
            )

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _RefusingSMTP)

    with caplog.at_level(logging.ERROR, logger="app.services.email.smtp_provider"):
        result = SmtpEmailProvider().send("jane.doe@example.com", "subject", "<p>body</p>")

    assert result is False
    assert "jane.doe@example.com" not in caplog.text
    assert "j***@example.com" in caplog.text
    assert "SMTPRecipientsRefused" in caplog.text


def test_an_email_provider_must_implement_send():
    from app.services.email.base import EmailProvider

    with pytest.raises(TypeError):
        EmailProvider()

    class _Lazy(EmailProvider):
        def send(self, to_email, subject, html_content):
            return super().send(to_email, subject, html_content)

    with pytest.raises(NotImplementedError):
        _Lazy().send("a@example.com", "subject", "<p>body</p>")


@pytest.mark.parametrize(
    "address,masked",
    [("jane.doe@example.com", "j***@example.com"), ("x@y.org", "x***@y.org"), ("garbage", "***")],
)
def test_mask_email(address, masked):
    assert mask_email(address) == masked


# -- LoggingEmailProvider -------------------------------------------------


def test_logging_provider_is_a_noop_and_returns_true(caplog):
    provider = LoggingEmailProvider()

    with caplog.at_level(logging.INFO, logger="app.services.email.logging_provider"):
        result = provider.send("user@example.com", "subject", "<p>body</p>")

    assert result is True
    assert any("Email suppressed" in record.message for record in caplog.records)


# -- get_email_provider() factory -----------------------------------------


def test_get_email_provider_returns_smtp_provider_when_configured(monkeypatch):
    monkeypatch.setattr(email_module.settings, "EMAIL_PROVIDER", "smtp")

    assert isinstance(email_module.get_email_provider(), SmtpEmailProvider)


def test_get_email_provider_returns_logging_provider_by_default(monkeypatch):
    monkeypatch.setattr(email_module.settings, "EMAIL_PROVIDER", "logging")

    assert isinstance(email_module.get_email_provider(), LoggingEmailProvider)
