"""Offline tests for app.logging_config (idempotent, env-driven, never guesses a bad level)."""
import logging

import pytest

from app import logging_config
from app.logging_config import APP_LOGGER_NAME, configure_logging


@pytest.fixture(autouse=True)
def _restore_app_logger():
    logger = logging.getLogger(APP_LOGGER_NAME)
    handlers, level = list(logger.handlers), logger.level
    yield
    logger.handlers[:] = handlers
    logger.setLevel(level)


def _own_handlers():
    return [h for h in logging.getLogger(APP_LOGGER_NAME).handlers if getattr(h, logging_config.HANDLER_MARK, False)]


def test_configure_logging_is_idempotent(monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    configure_logging()
    configure_logging()
    configure_logging()
    assert len(_own_handlers()) == 1


def test_default_level_is_info(monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    configure_logging()
    assert logging.getLogger(APP_LOGGER_NAME).level == logging.INFO


def test_log_level_from_env(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")
    configure_logging()
    assert logging.getLogger(APP_LOGGER_NAME).level == logging.DEBUG


def test_explicit_level_argument_wins_over_env(monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    configure_logging("ERROR")
    assert logging.getLogger(APP_LOGGER_NAME).level == logging.ERROR


@pytest.mark.parametrize("bad", ["verbose", "10", "", "  ", "WARN!"])
def test_invalid_log_level_falls_back_to_info_not_guessed(monkeypatch, caplog, bad):
    monkeypatch.setenv("LOG_LEVEL", bad)
    with caplog.at_level(logging.WARNING):
        configure_logging()
    assert logging.getLogger(APP_LOGGER_NAME).level == logging.INFO
    if bad.strip():
        assert any("LOG_LEVEL" in r.getMessage() for r in caplog.records)


def test_app_loggers_propagate_to_root_so_pytest_caplog_works(caplog):
    configure_logging()
    with caplog.at_level(logging.INFO, logger="app.alerts.dispatcher"):
        logging.getLogger("app.alerts.dispatcher").info("hello")
    assert [r.getMessage() for r in caplog.records] == ["hello"]
