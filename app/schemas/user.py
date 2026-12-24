import re
import unicodedata
from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    StrictBool,
    field_validator,
    model_validator,
    validate_email,
)

from app.core.passwords import BLOCKED_MESSAGE, is_blocked_password, normalize_password
from app.models.enums import UserRole
from app.schemas.common import (
    E164_PHONE_PATTERN,
    InputText,
    RequestBody,
    ResponseBody,
    input_schema,
)


class ConsentType(str, Enum):
    GDPR = "gdpr"
    MARKETING = "marketing"
    COOKIES = "cookies"
    PRIVACY_POLICY = "privacy_policy"



# The rules validate_new_password enforces, as the OpenAPI description of every
# field that sets a password. The limit is in bytes, not characters, so it is
# stated in words: `maxLength` counts characters and would be wrong for Unicode.
PASSWORD_RULES = (
    "At least 8 characters, any characters including spaces and Unicode; "
    "at most 72 bytes in UTF-8 (one non-ASCII character takes 2 to 4); "
    "not a commonly used password"
)


def validate_new_password(v: str) -> str:
    """Rules for a password being set (registration, reset); never login.
    Returns the NFC form, which is what gets hashed."""
    v = normalize_password(v)
    if len(v) < 8:
        raise ValueError('Password must be at least 8 characters long')
    # bcrypt hard-limits inputs to 72 bytes and raises instead of
    # truncating; reject oversized passwords here with a clean 422
    # rather than letting that surface as a 500 from the hasher.
    if len(v.encode('utf-8')) > 72:
        raise ValueError('Password must be at most 72 bytes long')
    if is_blocked_password(v):
        raise ValueError(BLOCKED_MESSAGE)
    return v


def normalize_email(email: str) -> str:
    """The one spelling of an email this application stores and compares:
    without surrounding blanks, in lower case. Case was significant before,
    so "Case@Example.com" and "case@example.com" became two accounts for
    one mailbox. Strictly the local part of an address may be case-
    sensitive (RFC 5321), but no mail provider in use treats it so, and
    two accounts for one mailbox are the worse problem. Lookups compare
    lower(email) as well, so rows stored before this keep working.

    Unicode text with more than one spelling of the same characters
    ("e" + U+0301 and U+00E9) is composed to NFC first (UAX #15; RFC 6531
    section 3.3 asks for NFC in internationalised local parts), so those
    are one account too. Composing again after lower() covers the few
    letters whose lower case is a sequence. ASCII is unchanged."""
    composed = unicodedata.normalize("NFC", email.strip())
    return unicodedata.normalize("NFC", composed.lower())


def canonical_email(email: str) -> str:
    """The spelling registration stores for this address, whichever of its
    spellings was typed: normalize_email, then the check behind EmailStr, which
    also maps the domain (IDNA, UTS #46: a full-width letter or full stop is the
    plain one). The account lookup and every counter kept per email use this one
    function; where they differed, one account had as many failed-login counts
    as its address has spellings. Text that is no address, or is longer than
    EmailStr accepts, has no account and stays as normalize_email leaves it."""
    normalized = normalize_email(email)
    try:
        return validate_email(normalized)[1]
    except ValueError:
        return normalized


class ConsentHistory(ResponseBody):
    type: ConsentType
    granted: bool
    timestamp: datetime
    ip_address: str | None = None
    user_agent: str | None = None
    # The privacy policy version in force when the choice was made (GDPR
    # Art. 7(1)); null on records written before 7.1.0.
    privacy_policy_version: str | None = None

    model_config = ConfigDict(from_attributes=True)

def _normalise_phone(v: str | None) -> str | None:
    if not v:
        return v
    # Remove any non-digit characters
    phone = re.sub(r'\D', '', v)
    # Basic international phone validation (5-15 digits)
    if not 5 <= len(phone) <= 15:
        raise ValueError('Invalid phone number length')
    return f"+{phone}"

def _without_formatting(v: Any) -> Any:
    """Input only, before E164_PHONE_PATTERN: "+1 (415) 555-0123" is the same
    number. The "+" is still the caller's to give."""
    return re.sub(r"[\s().-]", "", v) if isinstance(v, str) else v


class UserBase(BaseModel):
    """A user as stored and as served. The rules for a name and a number are
    input rules (UserCreate, UserUpdate): a stored row that breaks one (written
    before the rule, or edited in the database) must still be readable."""
    email: EmailStr
    full_name: str | None = None
    phone: str | None = Field(None, description="International phone number (5-15 digits)")

    @field_validator('phone')
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        # Normalised when it can be, served as stored when it cannot.
        try:
            return _normalise_phone(v)
        except ValueError:
            return v

class UserCreate(RequestBody, UserBase):
    full_name: InputText | None = Field(None, min_length=2, max_length=100)
    phone: str | None = Field(None, pattern=E164_PHONE_PATTERN, description="International phone number (5-15 digits)")

    @field_validator('phone', mode="before")
    @classmethod
    def validate_phone(cls, v: Any) -> Any:
        return _without_formatting(v)

    # No character-set or composition rule (NIST SP 800-63B-4 3.1.1.2); the
    # length floor is unchanged. Rules live in app.core.passwords.
    password: str = Field(..., min_length=8, description=PASSWORD_RULES)

    @field_validator('email', mode="before")
    @classmethod
    def normalise_email(cls, v):
        return normalize_email(v) if isinstance(v, str) else v

    @field_validator('password')
    @classmethod
    def validate_password_strength(cls, v):
        return validate_new_password(v)

    @model_validator(mode="after")
    def password_not_derived_from_email(self):
        if is_blocked_password(self.password, self.email):
            raise ValueError(BLOCKED_MESSAGE)
        return self

    gdpr_consent: StrictBool = Field(..., description="GDPR consent is required")
    privacy_policy_accepted: StrictBool = Field(..., description="Privacy policy must be accepted")
    marketing_consent: StrictBool | None = Field(default=False)

    # The two consents are required booleans that must be true (the validators
    # below refuse false): a registration is not made by declining them.
    model_config = ConfigDict(json_schema_extra=input_schema(
        rules={"gdpr_consent": {"const": True}, "privacy_policy_accepted": {"const": True}},
        model={"examples": [{
            "email": "jane.doe@example.com",
            "password": "correct horse battery staple 42",
            "full_name": "Jane Doe",
            "phone": "+14155550123",
            "gdpr_consent": True,
            "privacy_policy_accepted": True,
            "marketing_consent": False,
        }]},
    ))

    @field_validator('gdpr_consent')
    @classmethod
    def validate_gdpr_consent(cls, v):
        if not v:
            raise ValueError('GDPR consent is required')
        return v

    @field_validator('privacy_policy_accepted')
    @classmethod
    def validate_privacy_policy(cls, v):
        if not v:
            raise ValueError('Privacy policy must be accepted')
        return v

class UserUpdate(RequestBody):
    full_name: InputText | None = Field(None, min_length=2, max_length=100)
    phone: str | None = Field(None, pattern=E164_PHONE_PATTERN, description="International phone number (5-15 digits)")

    @field_validator('phone', mode="before")
    @classmethod
    def validate_phone(cls, v: Any) -> Any:
        return _without_formatting(v)
    marketing_consent: StrictBool | None = None

    # At least one member (update_current_user answers 400 to {}), and
    # marketing_consent may not be null.
    model_config = ConfigDict(json_schema_extra=input_schema(
        not_null=("marketing_consent",), model={"minProperties": 1},
    ))

    @field_validator('marketing_consent')
    @classmethod
    def reject_null(cls, v):
        """NOT NULL column. full_name and phone are nullable: null clears them."""
        if v is None:
            raise ValueError('may be omitted but cannot be null')
        return v

class UserResponse(ResponseBody, UserBase):
    id: int
    role: UserRole
    is_active: bool
    is_email_verified: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)

class Token(ResponseBody):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = Field(..., description="Seconds the access token is valid for (RFC 6749, section 5.1).")

    model_config = ConfigDict(json_schema_extra={"examples": [{
        "access_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.signature",
        "refresh_token": "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.signature",
        "token_type": "bearer",
        "expires_in": 900,
    }]})

# Far above any token this server issues: the longest carries an email address.
TOKEN_MAX_LENGTH = 8192


class RefreshTokenRequest(RequestBody):
    refresh_token: str = Field(..., max_length=TOKEN_MAX_LENGTH)

class LogoutRequest(RequestBody):
    # Not empty: "" signed the user out everywhere and was logged as one session.
    refresh_token: str | None = Field(None, min_length=1, max_length=TOKEN_MAX_LENGTH)

class PasswordReset(RequestBody):
    email: EmailStr

    @field_validator('email', mode="before")
    @classmethod
    def normalise_email(cls, v):
        return normalize_email(v) if isinstance(v, str) else v

class TokenBody(RequestBody):
    """Body of the routes that take an emailed token (email verification,
    reset-token check): in the body rather than the URL, where it would end
    up in access logs, browser history and Referer."""
    token: str = Field(..., min_length=1, max_length=TOKEN_MAX_LENGTH)


class NewPassword(RequestBody):
    new_password: str = Field(..., min_length=8, description=PASSWORD_RULES)

    @field_validator('new_password')
    @classmethod
    def validate_new_password_strength(cls, v):
        return validate_new_password(v)


class PasswordChange(NewPassword):
    current_password: str = Field(..., min_length=1)


class PasswordResetConfirm(TokenBody, NewPassword):
    """Body of the reset-by-token route: the token proves the right to set
    a password, so the current one is not sent. Both travel in the body:
    a token in the path would end up in access logs. A current_password
    (what clients sent before 4.0.0, when it was ignored) is refused like
    any other unknown member."""
