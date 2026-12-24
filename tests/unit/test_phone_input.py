"""A phone number is accepted the same way by the profile and by an address."""

import pytest
from pydantic import ValidationError

from app.schemas.address import AddressCreate
from app.schemas.user import UserCreate, UserUpdate

_ADDRESS = {
    "address_type": "home", "street": "Main St 1", "city": "Kyiv", "state": "Kyiv",
    "postal_code": "01001", "country": "Ukraine",
}
_ACCOUNT = {
    "email": "a@example.com", "password": "correct horse battery staple 42",
    "gdpr_consent": True, "privacy_policy_accepted": True,
}


def _stored(number):
    return {
        AddressCreate(**_ADDRESS, delivery_phone=number).delivery_phone,
        UserCreate(**_ACCOUNT, phone=number).phone,
        UserUpdate(phone=number).phone,
    }


def test_a_formatted_number_is_accepted_and_normalised_everywhere():
    assert _stored("+1 (415) 555-0123") == {"+14155550123"}


@pytest.mark.parametrize("schema, values", [(UserCreate, _ACCOUNT), (UserUpdate, {})])
@pytest.mark.parametrize("number", ["123", "+0 123 456", "14155550123", 14155550123])
def test_a_number_that_is_not_one_is_still_refused(schema, values, number):
    with pytest.raises(ValidationError, match="phone"):
        schema(**values, phone=number)
