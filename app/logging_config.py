"""Logging setup for the application entry points (CLI, Streamlit).

Domain modules never configure logging: they only call ``logging.getLogger(__name__)``. An entry
point calls :func:`configure_logging` once; calling it again (Streamlit re-runs the script on every
interaction) does not add a second handler.

Messages are ``key=value`` pairs with lazy ``%s`` arguments, e.g.
``logger.warning("ocr_failed file=%s page=%s", name, page, exc_info=True)``.
No document text and no recipient address goes into log messages at INFO, with ONE deliberate exception:
``dispatch_alerts(dry_run=True)`` logs the recipient and the digest/SMS content at INFO (``app.alerts.dispatcher``),
because showing what would be sent, and to whom, is the purpose of ``--dry-run``. The notifier simulations keep
the recipient and the message body at DEBUG, and a real send logs neither.
"""
import logging
import os
from typing import Optional

APP_LOGGER_NAME = "app"
HANDLER_MARK = "_app_logging_handler"
DEFAULT_LEVEL = logging.INFO
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"

_logger = logging.getLogger(__name__)


def _resolve_level(raw: Optional[str]) -> int:
    """Map a level name to its number. An unknown name falls back to INFO (and says so), never a guess."""
    if raw is None or not raw.strip():
        return DEFAULT_LEVEL
    level = logging.getLevelName(raw.strip().upper())
    if isinstance(level, int):
        return level
    _logger.warning("invalid_log_level LOG_LEVEL=%r fallback=%s", raw, logging.getLevelName(DEFAULT_LEVEL))
    return DEFAULT_LEVEL


def configure_logging(level: Optional[str] = None) -> None:
    """Attach one stderr handler to the ``app`` logger. Level: argument, else ``LOG_LEVEL``, else INFO."""
    app_logger = logging.getLogger(APP_LOGGER_NAME)
    app_logger.setLevel(_resolve_level(level if level is not None else os.getenv("LOG_LEVEL")))
    if any(getattr(h, HANDLER_MARK, False) for h in app_logger.handlers):
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    setattr(handler, HANDLER_MARK, True)
    app_logger.addHandler(handler)
