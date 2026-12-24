"""Input schemas for accounts (app/schemas/user.py), property by property."""

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from app.core.passwords import is_blocked_password
from app.schemas.user import PasswordReset, UserCreate, canonical_email, normalize_email

# Local parts and domains that email-validator accepts, in mixed case.
_local = st.from_regex(r"[A-Za-z][A-Za-z0-9._]{0,15}[A-Za-z0-9]", fullmatch=True).filter(
    lambda s: ".." not in s
)
_domain = st.from_regex(r"[A-Za-z][A-Za-z0-9]{1,10}\.(com|org|NET|De)", fullmatch=True)
_PASSWORD = "Str0ngPass"
# A local part inside the password ("R0NG@a0.com" vs "Str0ngPass") is refused
# by the password rule, which is not what these tests are about.
_emails = st.builds(lambda local, domain: f"{local}@{domain}", _local, _domain).filter(
    lambda email: not is_blocked_password(_PASSWORD, email)
)
_blanks = st.sampled_from(["", " ", "  ", "\t"])


def _registration(**overrides):
    return {
        "email": "jane@example.com",
        "password": _PASSWORD,
        "gdpr_consent": True,
        "privacy_policy_accepted": True,
        **overrides,
    }


@given(st.text())
def test_normalize_email_is_idempotent(text):
    once = normalize_email(text)
    assert normalize_email(once) == once
    assert once == once.strip()


@given(_emails, _blanks, _blanks)
def test_every_spelling_of_an_address_registers_as_the_same_email(email, before, after):
    spellings = {email, email.upper(), email.lower(), email.swapcase(), f"{before}{email}{after}"}
    stored = {UserCreate(**_registration(email=spelling)).email for spelling in spellings}
    assert stored == {email.lower()}


@given(_emails)
def test_a_reset_request_is_normalised_like_a_registration(email):
    assert PasswordReset(email=email.upper()).email == UserCreate(
        **_registration(email=email)
    ).email


@pytest.mark.parametrize("email", ["not-an-email", "", "a@", "@example.com", None, 42])
def test_what_is_not_an_email_is_still_refused(email):
    with pytest.raises(ValidationError):
        UserCreate(**_registration(email=email))


# --- password policy ------------------------------------------------------


@pytest.mark.parametrize(
    "password,reason",
    [
        ("Sh0rt", "at least 8 characters"),
        ("qwertyuiop", "on the common-password blocklist"),
        ("12345678", "on the common-password blocklist"),
        ("A1" + "a" * 71, "more than 72 bytes"),
    ],
)
def test_weak_or_unusable_passwords_are_refused(password, reason):
    with pytest.raises(ValidationError):
        UserCreate(**_registration(password=password))


@pytest.mark.parametrize(
    "password",
    ["Str0ngPass", "a1@$!%*#?&", "A1" + "a" * 70, "onlyletters", "With space1", "Pässwörd12", "correct horse battery"],
)
def test_good_passwords_are_accepted(password):
    assert UserCreate(**_registration(password=password)).password == password


# No composition rule: the only reasons to refuse an 8..72 character
# password are the blocklist and the context words (email name, service).
@given(st.from_regex(r"[A-Za-z0-9@$!%*#?&]{8,72}", fullmatch=True))
def test_the_policy_is_the_blocklist_and_nothing_else(password):
    blocked = is_blocked_password(password, "jane@example.com")
    try:
        UserCreate(**_registration(password=password))
    except ValidationError:
        assert blocked
    else:
        assert not blocked


@pytest.mark.parametrize("consent", ["gdpr_consent", "privacy_policy_accepted"])
def test_registration_needs_both_consents(consent):
    with pytest.raises(ValidationError):
        UserCreate(**_registration(**{consent: False}))


def test_normalize_email_composes_canonically_equivalent_spellings():
    assert normalize_email("é@example.com") == normalize_email("é@example.com")
    assert normalize_email("É@Example.com") == "é@example.com"
    assert normalize_email("  Jane@Example.com ") == "jane@example.com"


@given(st.text())
def test_normalize_email_output_is_nfc(text):
    import unicodedata

    once = normalize_email(text)
    assert unicodedata.is_normalized("NFC", once)


@given(_emails)
def test_canonical_email_is_what_registration_stores(email):
    assert canonical_email(email) == UserCreate(**_registration(email=email)).email


def test_canonical_email_leaves_text_that_is_no_address_alone():
    assert canonical_email(" Not An Address ") == "not an address"
    # Past the length EmailStr reads, and so never parsed: parsing 1 MB of
    # local part held the event loop for a second.
    oversized = "a" * 3000 + "@\uff45xample.com"
    assert canonical_email(oversized) == oversized
