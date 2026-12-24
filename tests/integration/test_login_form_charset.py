"""The login form is read as UTF-8, whatever charset its Content-Type names.

Starlette before 1.11 decoded multipart fields with the codec the client named,
on the event loop and before any rate limit. "punycode" takes quadratic time, so
one unauthenticated request stopped the worker (CVE-2026-155725). A codec that
gives other text shows the same choice without measuring time.
"""
import pytest

LOGIN = "/api/v1/users/login"
BOUNDARY = "form-boundary"


def _multipart(fields: dict[str, str]) -> bytes:
    parts = "".join(
        f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        for name, value in fields.items()
    )
    return f"{parts}--{BOUNDARY}--\r\n".encode()


@pytest.mark.parametrize("charset", ["punycode", "utf-7", "utf-16"])
def test_the_client_does_not_choose_the_codec_of_the_login_form(
    client, valid_registration_payload, charset
):
    # "+AGE-" is "a" in UTF-7, and the trailing "-" is a delimiter in punycode.
    account = {**valid_registration_payload, "password": "passphrase +AGE- long-"}
    assert client.post("/api/v1/users/register", json=account).status_code == 202

    response = client.post(
        LOGIN,
        content=_multipart({"username": account["email"], "password": account["password"]}),
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}; charset={charset}"},
    )

    assert response.status_code == 200, response.text
