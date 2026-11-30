"""HeadMiddleware at the raw ASGI level (app/core/head.py): TestClient and
httpx discard the body of a HEAD response, so what the middleware puts on the
wire is only visible in the messages it sends."""

import asyncio

from app.core.head import HeadMiddleware


def _run(method, app_messages, path="/thing"):
    sent = []

    async def app(scope, receive, send):
        for message in app_messages:
            await send(message)

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": method, "path": path, "headers": []}
    asyncio.run(HeadMiddleware(app)(scope, receive, send))
    return sent


START = {"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"5")]}


def test_head_response_ends_with_an_empty_body_and_no_more_body():
    sent = _run("HEAD", [START, {"type": "http.response.body", "body": b"hello"}])

    assert sent[0] == START
    assert sent[1] == {"type": "http.response.body", "body": b"", "more_body": False}


def test_head_of_a_streamed_response_keeps_the_stream_open_until_its_last_chunk():
    sent = _run("HEAD", [
        START,
        {"type": "http.response.body", "body": b"ab", "more_body": True},
        {"type": "http.response.body", "body": b"cd", "more_body": True},
        {"type": "http.response.body", "body": b"ef", "more_body": False},
    ])

    bodies = sent[1:]
    assert [m["type"] for m in bodies] == ["http.response.body"] * 3
    assert [m["body"] for m in bodies] == [b"", b"", b""]
    assert [m["more_body"] for m in bodies] == [True, True, False]


def test_get_keeps_its_body():
    sent = _run("GET", [START, {"type": "http.response.body", "body": b"hello"}])

    assert sent[1] == {"type": "http.response.body", "body": b"hello"}
