"""SmtpEmailProvider at the smtplib boundary: what it connects with and logs
in with, the headers of the message, and how the text/plain alternative is
made from the HTML (app/services/email/smtp_provider.py)."""

import re
from email import message_from_bytes, policy
from email.utils import getaddresses

import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.services.email import smtp_provider as smtp_provider_module
from app.services.email.base import mask_email
from app.services.email.smtp_provider import SmtpEmailProvider, html_to_text


@pytest.fixture
def wire(monkeypatch):
    """Everything the provider says to smtplib, in order."""
    calls = []

    class _Server:
        def __init__(self, host, port, timeout):
            calls.append(("connect", host, port, timeout))

        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def starttls(self, *, context=None):
            calls.append(("starttls",))

        def login(self, user, password):
            calls.append(("login", user, password))

        def send_message(self, message):
            calls.append(("send", message))

    monkeypatch.setattr(smtp_provider_module.smtplib, "SMTP", _Server)
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.net")
    monkeypatch.setattr(settings, "SMTP_PORT", 2525)
    monkeypatch.setattr(settings, "SMTP_USER", "mailer")
    monkeypatch.setattr(settings, "SMTP_PASSWORD", SecretStr("s3cret"))
    monkeypatch.setattr(settings, "SMTP_TIMEOUT_SECONDS", 7)
    monkeypatch.setattr(settings, "EMAILS_FROM_NAME", "Acme Shop")
    monkeypatch.setattr(settings, "EMAILS_FROM_EMAIL", "shop@mail.example.com")
    return calls


def test_the_provider_connects_and_logs_in_with_the_configured_settings(wire):
    assert SmtpEmailProvider().send("user@example.com", "subject", "<p>body</p>") is True

    assert [call[0] for call in wire] == ["connect", "starttls", "login", "send"]
    assert wire[0] == ("connect", "smtp.example.net", 2525, 7)
    assert wire[2] == ("login", "mailer", "s3cret")


def test_the_message_is_from_the_configured_sender_to_the_recipient(wire):
    SmtpEmailProvider().send("user@example.com", "the subject", "<p>body</p>")

    message = wire[-1][1]
    assert message["From"] == "Acme Shop <shop@mail.example.com>"
    assert message["To"] == "user@example.com"
    assert message["Subject"] == "the subject"


@pytest.mark.parametrize("name", ["Shop, Inc.", "Müller", "Магазин"])
def test_any_sender_name_leaves_the_sender_address_readable(wire, monkeypatch, name):
    # "Shop, Inc. <a@b>" is two addresses to smtplib, and a header that is
    # encoded as a whole hides the address in the encoded word.
    monkeypatch.setattr(settings, "EMAILS_FROM_NAME", name)

    SmtpEmailProvider().send("user@example.com", "s", "<p>body</p>")

    received = message_from_bytes(wire[-1][1].as_bytes(), policy=policy.default)
    [sender] = received["From"].addresses
    assert (sender.display_name, sender.addr_spec) == (name, "shop@mail.example.com")
    # What smtplib takes the envelope sender from.
    assert getaddresses([wire[-1][1]["From"]])[0][1] == "shop@mail.example.com"


@pytest.mark.parametrize("address, sent_to", [
    ("user@münchen.de", "user@xn--mnchen-3ya.de"),
    ("josé@example.com", "josé@example.com"),  # no ASCII form: the server needs SMTPUTF8
])
def test_a_unicode_domain_is_sent_in_its_ascii_form(wire, address, sent_to):
    SmtpEmailProvider().send(address, "s", "<p>body</p>")

    assert wire[-1][1]["To"] == sent_to


def test_the_message_id_is_in_the_senders_domain_and_only_there(wire):
    SmtpEmailProvider().send("user@example.com", "s", "<p>body</p>")

    message_id = wire[-1][1]["Message-ID"]
    assert re.fullmatch(r"<[^@]+@mail\.example\.com>", message_id)


def test_the_message_has_a_date(wire):
    SmtpEmailProvider().send("user@example.com", "s", "<p>body</p>")

    assert wire[-1][1]["Date"].endswith(" -0000")


@pytest.mark.parametrize(
    "address,masked",
    [("a@b@c.com", "a***@b@c.com"), ("@c.com", "***@c.com")],
)
def test_mask_email_splits_at_the_first_at_sign(address, masked):
    assert mask_email(address) == masked


# -- html_to_text ---------------------------------------------------------


def test_text_after_a_paragraph_starts_at_the_line_start():
    assert html_to_text("<p>a</p><p> b</p><p>Xray</p>") == "a\n\nb\n\nXray\n"


def test_a_paragraph_ending_in_x_keeps_its_x():
    assert html_to_text("<p>MAX</p><p>next</p>") == "MAX\n\nnext\n"


def test_repeated_line_breaks_make_one_line_break():
    assert html_to_text("a<br><br>b") == "a\nb\n"


def test_a_line_break_after_a_paragraph_adds_no_blank_line():
    assert html_to_text("<p>a</p><br>b") == "a\n\nb\n"


def test_trailing_spaces_before_a_break_are_dropped():
    assert html_to_text("<p>a   </p><p>b</p>") == "a\n\nb\n"


def test_whitespace_runs_collapse_outside_pre_and_not_after_it():
    assert html_to_text("<pre>x   y</pre><p>a   b</p>") == "x   y\n\na b\n"


def test_two_pre_blocks_in_a_row():
    assert html_to_text("<pre>a</pre><pre>b</pre>") == "a\n\nb\n"


def test_nested_pre_stays_preformatted_until_the_outer_one_ends():
    assert html_to_text("<pre>a<pre>b</pre>x   y</pre><p>c   d</p>") == "a\n\nb\n\nx   y\n\nc d\n"


def test_more_than_one_blank_line_in_pre_is_cut_to_one():
    assert html_to_text("<pre>a\n\n\n\nb</pre>") == "a\n\nb\n"


def test_chunks_of_text_are_joined_without_a_separator():
    assert html_to_text("<p>one <b>two</b> three</p>") == "one two three\n"


def test_a_link_shows_its_address_after_the_whole_link_text():
    assert html_to_text('<p><a href="https://x.example/p"><b>go</b> now</a></p>') == "go now (https://x.example/p)\n"


def test_a_link_without_an_address_is_just_its_text():
    assert html_to_text("<p><a>go</a> on</p>") == "go on\n"


def test_table_cells_are_separated_and_a_cell_ending_in_x_keeps_it():
    html = "<table><tr><td>MAX </td><td>b</td></tr><tr><th>c </th><td>d</td></tr></table>"

    assert html_to_text(html) == "MAX | b\nc | d\n"


def test_text_after_a_head_title_is_still_skipped():
    assert html_to_text("<head><title>T</title>stray</head><body>Hello</body>") == "Hello\n"
