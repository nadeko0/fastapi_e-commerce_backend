"""AccessLogMiddleware fields that need a controlled clock or a missing client
(app/core/access_log.py)."""

import asyncio
import logging

import app.core.access_log as access_log
from app.core.access_log import AccessLogMiddleware


def _log_one_request(caplog, client, clock=None):
    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        pass

    scope = {"type": "http", "method": "GET", "path": "/x", "headers": [], "client": client}
    with caplog.at_level(logging.INFO, logger="app.access"):
        asyncio.run(AccessLogMiddleware(app)(scope, receive, send))
    (record,) = [r for r in caplog.records if r.name == "app.access"]
    return record


def test_duration_is_milliseconds_rounded_to_two_decimals(caplog, monkeypatch):
    readings = iter([100.0, 100.1234567])
    monkeypatch.setattr(access_log.time, "perf_counter", lambda: next(readings))

    record = _log_one_request(caplog, ("203.0.113.7", 40000))

    assert record.duration_ms == 123.46


def test_a_request_with_an_unknown_client_is_logged_with_a_null_address(caplog):
    # ForwardedClientMiddleware makes the client None for a server-rewritten
    # X-Forwarded-For; the log line must not break the request.
    record = _log_one_request(caplog, None)

    assert record.client_ip is None
    assert record.status == 200


def test_a_known_client_is_logged_by_host(caplog):
    assert _log_one_request(caplog, ("203.0.113.7", 40000)).client_ip == "203.0.113.7"
