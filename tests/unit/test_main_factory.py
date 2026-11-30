"""The application factory: importing app.main builds the app but does not
configure logging; starting the app does (app/main.py)."""

import os
import subprocess
import sys

from fastapi.testclient import TestClient

import app.main as main_module
from app.main import create_app

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Patching the name before importing app.main proves the import itself does
# not call it (app.main binds setup_logging with `from ... import`). A fresh
# interpreter, because the test session has already imported the module.
_IMPORT_PROBE = """
import logging

from app.core import logging_config

calls = []
logging_config.setup_logging = lambda *args, **kwargs: calls.append(1)

import app.main  # noqa: E402

assert calls == [], f"setup_logging called at import: {calls}"
assert logging.getLogger().handlers == [], logging.getLogger().handlers
print("ok")
"""


def test_importing_the_module_does_not_configure_logging():
    result = subprocess.run(
        [sys.executable, "-c", _IMPORT_PROBE],
        cwd=_ROOT,
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "ok"


def test_starting_the_application_configures_logging_once(monkeypatch):
    calls = []
    monkeypatch.setattr(main_module, "setup_logging", lambda: calls.append(1))

    with TestClient(main_module.app) as client:
        assert client.get("/livez").status_code == 200

    assert calls == [1]


def test_create_app_does_not_configure_logging(monkeypatch):
    calls = []
    monkeypatch.setattr(main_module, "setup_logging", lambda: calls.append(1))

    create_app()

    assert calls == []


def _paths(application):
    return sorted(application.openapi()["paths"])


def test_create_app_returns_a_new_application_with_the_same_routes():
    first = create_app()
    second = create_app()

    assert first is not second
    assert first.routes is not second.routes
    assert _paths(first) == _paths(second)
    assert len(first.routes) == len(second.routes)
    assert len(first.routes) > 1
