"""Production logging: application INFO events are written, timestamps are RFC 3339."""

import json
import logging
import logging.config
import re
from datetime import UTC, datetime
from decimal import Decimal
from logging.handlers import RotatingFileHandler

import pytest

from app.core import logging_config
from app.core.config import Settings, settings

RFC_3339_UTC = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")


@pytest.fixture
def configure(tmp_path):
    root = logging.getLogger()
    app_logger = logging.getLogger("app")
    saved = (root.handlers[:], root.level, app_logger.level)
    path = tmp_path / "app.log"

    def run(**values):
        values.setdefault("LOG_FILE", str(path))
        logging_config.setup_logging(settings.model_copy(update=values))
        for handler in root.handlers:
            handler.flush()
        return path

    yield run
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = saved[0], saved[1]
    app_logger.setLevel(saved[2])


def _records(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("name", ["app.api.v1.users", "app.core.security", "app.services.redis"])
def test_production_writes_info_from_the_application_loggers(configure, name):
    path = configure(ENVIRONMENT="production")
    logging.getLogger(name).info("gdpr export queued for user 7")
    messages = [r["message"] for r in _records(path)]
    assert "gdpr export queued for user 7" in messages


@pytest.mark.parametrize("name", ["sqlalchemy.engine", "uvicorn.access", "httpx", "httpcore"])
def test_production_still_drops_info_from_third_party_loggers(configure, name):
    path = configure(ENVIRONMENT="production")
    logging.getLogger(name).info("noisy third-party line")
    assert "noisy third-party line" not in path.read_text(encoding="utf-8")


def test_production_does_not_write_debug(configure):
    path = configure(ENVIRONMENT="production")
    logging.getLogger("app.api.v1.users").debug("debug line")
    assert "debug line" not in path.read_text(encoding="utf-8")


def test_log_level_raises_the_threshold(configure):
    path = configure(ENVIRONMENT="production", LOG_LEVEL="WARNING")
    logging.getLogger("app.api.v1.users").info("info line")
    logging.getLogger("app.api.v1.users").warning("warning line")
    messages = [r["message"] for r in _records(path)]
    assert "warning line" in messages
    assert "info line" not in messages


def test_log_level_defaults_to_info():
    assert Settings(_env_file=None).LOG_LEVEL == "INFO"


def test_debug_is_refused_outside_development_and_test():
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        Settings(_env_file=None, ENVIRONMENT="production", LOG_LEVEL="DEBUG")
    assert Settings(_env_file=None, ENVIRONMENT="development", LOG_LEVEL="DEBUG")


def test_timestamps_are_rfc_3339_utc_with_milliseconds(configure):
    path = configure(ENVIRONMENT="production")
    logging.getLogger("app.x").info("stamped")
    stamps = [r["timestamp"] for r in _records(path)]
    assert stamps
    assert all(RFC_3339_UTC.match(s) for s in stamps), stamps


def test_timestamp_is_the_record_creation_time_in_utc():
    record = logging.LogRecord("app.x", logging.INFO, "f", 1, "m", (), None)
    record.created = 1792764309.123  # 2026-10-23T14:05:09.123Z
    assert logging_config.JSONFormatter().formatTime(record) == "2026-10-23T14:05:09.123Z"


def _stdout_records(capsys):
    return [json.loads(line) for line in capsys.readouterr().out.splitlines()]


def test_production_writes_application_info_to_stdout_as_json(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.api.v1.users").info("to the event stream")
    records = _stdout_records(capsys)
    assert [r["message"] for r in records] == ["to the event stream"]
    assert records[0]["level"] == "INFO"
    assert records[0]["logger"] == "app.api.v1.users"
    assert RFC_3339_UTC.match(records[0]["timestamp"])


def test_stdout_follows_log_level_and_drops_third_party_info(configure, capsys):
    configure(ENVIRONMENT="production", LOG_LEVEL="WARNING")
    capsys.readouterr()
    logging.getLogger("app.x").info("info line")
    logging.getLogger("app.x").warning("warning line")
    logging.getLogger("httpx").info("third party info")
    logging.getLogger("httpx").warning("third party warning")
    messages = [r["message"] for r in _stdout_records(capsys)]
    assert messages == ["warning line", "third party warning"]


def test_nothing_is_written_to_stderr(configure, capsys):
    configure(ENVIRONMENT="production")
    logging.getLogger("app.x").error("an error")
    assert capsys.readouterr().err == ""


def test_a_record_is_written_once_to_stdout_and_once_to_the_file(configure, capsys):
    path = configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.x").warning("only once")
    assert [r["message"] for r in _stdout_records(capsys)] == ["only once"]
    assert [r["message"] for r in _records(path)].count("only once") == 1
    assert len(logging.getLogger().handlers) == 2


def test_setup_twice_does_not_duplicate_records(configure, capsys):
    configure(ENVIRONMENT="production")
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.x").warning("again")
    assert [r["message"] for r in _stdout_records(capsys)] == ["again"]


def test_empty_log_file_writes_no_file_and_keeps_stdout(configure, tmp_path, capsys):
    configure(ENVIRONMENT="production", LOG_FILE="")
    capsys.readouterr()
    logging.getLogger("app.x").info("stdout only")
    assert [r["message"] for r in _stdout_records(capsys)] == ["stdout only"]
    assert not (tmp_path / "app.log").exists()
    assert list(tmp_path.iterdir()) == []


def test_log_file_creates_missing_directories(configure, tmp_path):
    path = tmp_path / "nested" / "dir" / "app.log"
    configure(ENVIRONMENT="production", LOG_FILE=str(path))
    logging.getLogger("app.x").info("in a new directory")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "in a new directory" in path.read_text(encoding="utf-8")


def test_log_file_is_unset_by_default(monkeypatch):
    monkeypatch.delenv("LOG_FILE")
    assert Settings(_env_file=None).LOG_FILE is None


def test_unset_log_file_adds_no_file_handler_and_creates_no_directory(configure, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    configure(ENVIRONMENT="production", LOG_FILE=None)
    capsys.readouterr()
    logging.getLogger("app.x").info("stdout only")
    assert [type(h) for h in logging.getLogger().handlers] == [logging.StreamHandler]
    assert [r["message"] for r in _stdout_records(capsys)] == ["stdout only"]
    assert list(tmp_path.iterdir()) == []


def test_set_log_file_adds_a_rotating_file_handler(configure):
    path = configure(ENVIRONMENT="production")
    assert any(
        isinstance(h, RotatingFileHandler) and h.baseFilename == str(path)
        for h in logging.getLogger().handlers
    )


def test_an_exception_is_written_with_its_traceback(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logger = logging.getLogger("app.api.v1.users")
    try:
        raise ValueError("boom")
    except ValueError:
        logger.exception("failed")
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert records[0]["message"] == "failed"
    assert records[0]["level"] == "ERROR"
    assert "Traceback" in records[0]["exception"]
    assert "ValueError" in records[0]["exception"]
    assert "boom" in records[0]["exception"]


def test_a_record_without_an_exception_has_no_exception_field(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.api.v1.users").info("plain message")
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert "exception" not in records[0]


def test_a_record_with_stack_info_writes_it_as_stack_info(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.api.v1.users").warning("with a stack", stack_info=True)
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert records[0]["stack_info"].startswith("Stack (most recent call last)")


def test_a_record_without_stack_info_has_no_stack_info_key(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.api.v1.users").warning("no stack")
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert "stack_info" not in records[0]


def test_a_value_json_cannot_encode_is_written_as_its_str(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    when = datetime(2026, 10, 23, 14, 5, 9, tzinfo=UTC)
    logging.getLogger("app.api.v1.users").info(
        "payment recorded",
        extra={"amount": Decimal("12.50"), "when": when},
    )
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert records[0]["extra"] == {"amount": "12.50", "when": str(when)}


def test_extra_carries_only_the_caller_fields(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.api.v1.users").info("order updated", extra={"order_id": 7})
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert records[0]["extra"] == {"order_id": 7}


def test_a_record_without_extra_fields_has_no_extra_key(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    logging.getLogger("app.api.v1.users").info("plain message")
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert "extra" not in records[0]


@pytest.fixture
def restore_uvicorn_loggers():
    names = ("uvicorn", "uvicorn.error", "uvicorn.access")
    saved = {
        name: (
            logging.getLogger(name).handlers[:],
            logging.getLogger(name).level,
            logging.getLogger(name).propagate,
        )
        for name in names
    }
    yield
    for name, (handlers, level, propagate) in saved.items():
        logger = logging.getLogger(name)
        for handler in logger.handlers[:]:
            logger.removeHandler(handler)
            handler.close()
        for handler in handlers:
            logger.addHandler(handler)
        logger.setLevel(level)
        logger.propagate = propagate


def test_uvicorn_log_config_formats_uvicorn_error_as_json(restore_uvicorn_loggers, capsys):
    logging.config.dictConfig(logging_config.UVICORN_LOG_CONFIG)
    capsys.readouterr()
    logging.getLogger("uvicorn.error").info("Started server process [1]")
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert records[0]["logger"] == "uvicorn.error"
    assert records[0]["level"] == "INFO"
    assert records[0]["message"] == "Started server process [1]"


def test_uvicorn_color_message_is_not_written_to_json(restore_uvicorn_loggers, capsys):
    logging.config.dictConfig(logging_config.UVICORN_LOG_CONFIG)
    capsys.readouterr()
    logging.getLogger("uvicorn.error").info(
        "Started server process [%d]",
        1,
        extra={"color_message": "Started server process [\x1b[36m%d\x1b[0m]"},
    )
    records = _stdout_records(capsys)
    assert len(records) == 1
    assert records[0]["message"] == "Started server process [1]"
    assert "color_message" not in records[0].get("extra", {})
    assert "\x1b" not in json.dumps(records[0])


def test_non_ascii_message_is_written_without_unicode_escapes(configure, capsys):
    configure(ENVIRONMENT="production")
    capsys.readouterr()
    text = "Заказ оплачен é"
    logging.getLogger("app.api.v1.orders").info(text)
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1
    assert text in lines[0]
    assert "\\u" not in lines[0]
    assert json.loads(lines[0])["message"] == text


def _file_handler():
    (handler,) = [h for h in logging.getLogger().handlers if isinstance(h, RotatingFileHandler)]
    return handler


def test_file_handler_rotates_at_100_mb_and_keeps_5_backups(configure):
    configure(ENVIRONMENT="production")
    handler = _file_handler()
    assert handler.maxBytes == 100 * 1024 * 1024
    assert handler.backupCount == 5


def test_file_handler_writes_utf_8_whatever_the_locale(configure):
    path = configure(ENVIRONMENT="production")
    assert _file_handler().encoding == "utf-8"
    logging.getLogger("app.x").info("Заказ оплачен é")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "Заказ оплачен é" in path.read_bytes().decode("utf-8")


def test_development_writes_info_from_third_party_loggers(configure):
    path = configure(ENVIRONMENT="development")
    assert logging.getLogger().level == logging.INFO
    logging.getLogger("thirdparty.lib").info("sql echo line")
    for handler in logging.getLogger().handlers:
        handler.flush()
    assert "sql echo line" in path.read_text(encoding="utf-8")


def test_production_root_level_is_warning(configure):
    configure(ENVIRONMENT="production")
    assert logging.getLogger().level == logging.WARNING


def test_startup_line_is_written_by_the_module_logger_in_production(configure):
    path = configure(ENVIRONMENT="production")
    startup = [r for r in _records(path) if r["message"].startswith("Starting application")]
    assert [r["logger"] for r in startup] == ["app.core.logging_config"]
