"""Offline tests: failure paths that used to print() now log, with the same fallback return values."""
import dataclasses
import logging
import sqlite3
import sys
from datetime import date

import pytest
from PIL import Image

from app.ai import gemini
from alerts_support import add_recipient, dispatch_alerts
from app.alerts import run as alerts_run, store
from app.alerts.notifiers import SmtpEmailNotifier, TwilioSmsNotifier
from app.alerts.store import get_connection, upsert_deadline
from app.logging_config import APP_LOGGER_NAME
from app.rag import loader, retriever, vectorstore
from app.services import alerts as alerts_service
from app.services.bootstrap import build_default_context
from app.services.errors import InvalidRecipient


def _messages(caplog, logger_name, level):
    return [r.getMessage() for r in caplog.records if r.name == logger_name and r.levelno == level]


# ---------------------------------------------------------------- RAG


def test_ocr_failure_logs_warning_and_returns_empty_string(monkeypatch, caplog):
    def boom(image, prompt):
        raise RuntimeError("vision down")

    monkeypatch.setattr(loader, "transcribe_image_with_vision", boom)
    with caplog.at_level(logging.WARNING, logger="app.rag.loader"):
        out = loader._transcribe_page_image(Image.new("RGB", (10, 10)), 3, "scan.pdf")
    assert out == ""
    msgs = _messages(caplog, "app.rag.loader", logging.WARNING)
    assert len(msgs) == 1 and "scan.pdf" in msgs[0] and "3" in msgs[0] and "vision down" in msgs[0]


class _FailingQueryCollection:
    def count(self):
        return 5

    def query(self, **kwargs):
        raise RuntimeError("chroma query exploded")


def test_retriever_failure_logs_warning_and_returns_empty_list(monkeypatch, caplog):
    monkeypatch.setattr(retriever, "get_chroma_collection", lambda name: _FailingQueryCollection())
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: [[0.1, 0.2]])
    with caplog.at_level(logging.WARNING, logger="app.rag.retriever"):
        assert retriever.retrieve_relevant_chunks("domanda") == []
    msgs = _messages(caplog, "app.rag.retriever", logging.WARNING)
    assert len(msgs) == 1 and "chroma query exploded" in msgs[0]


class _FailingDeleteCollection:
    def delete(self, **kwargs):
        raise RuntimeError("delete failed")


def test_vectorstore_delete_failure_logs_warning_and_does_not_raise(monkeypatch, caplog):
    monkeypatch.setattr(vectorstore, "get_or_create_collection", lambda name="x": _FailingDeleteCollection())
    with caplog.at_level(logging.WARNING, logger="app.rag.vectorstore"):
        vectorstore.remove_document_from_chromadb("contratto.pdf")
    msgs = _messages(caplog, "app.rag.vectorstore", logging.WARNING)
    assert len(msgs) == 1 and "contratto.pdf" in msgs[0] and "delete failed" in msgs[0]


# ---------------------------------------------------------------- Gemini retry


class _FakeAPIError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class _RateLimitedClient:
    def __init__(self, api_key=None):
        self.models = self

    def generate_content(self, **kwargs):
        raise _FakeAPIError("429 quota exceeded, retry in 7.2s")


def test_quota_wait_logs_warning_with_delay_and_never_prints(monkeypatch, caplog, capsys):
    sleeps = []
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key")
    monkeypatch.delenv("GEMINI_API_KEYS", raising=False)
    monkeypatch.setattr(gemini, "APIError", _FakeAPIError)
    monkeypatch.setattr(gemini.genai, "Client", _RateLimitedClient)
    monkeypatch.setattr(gemini.time, "sleep", lambda s: sleeps.append(s))

    with caplog.at_level(logging.WARNING, logger="app.ai.gemini"):
        with pytest.raises(RuntimeError, match="rate-limited"):
            gemini.generate_structured_json("prompt", max_attempts=2)

    assert sleeps == [9]  # int(7.2) + 2
    msgs = _messages(caplog, "app.ai.gemini", logging.WARNING)
    assert len(msgs) == 1 and "9" in msgs[0] and "1/2" in msgs[0].replace(" ", "")
    assert capsys.readouterr().out == ""


# ---------------------------------------------------------------- Alerts

@pytest.fixture
def restore_app_logger():
    """`run.main()` configures the `app` logger; put it back so other tests keep clean logging."""
    app_logger = logging.getLogger(APP_LOGGER_NAME)
    handlers, level = list(app_logger.handlers), app_logger.level
    yield
    app_logger.handlers[:] = handlers
    app_logger.setLevel(level)


@pytest.fixture
def unconfigured_notifiers(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "localhost")
    for name in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM"):
        monkeypatch.setenv(name, "")


def _seed_due_soon():
    upsert_deadline("d_log", "m1", "s1", "f1", "Revisione estintori", "2026-10-15", [30, 15, 7], "doc.pdf", 1)
    add_recipient("email", "audit@example.it")
    add_recipient("sms", "+390000000000")


def _alert_log_rows(status=None):
    sql, params = "SELECT COUNT(*) FROM alert_log", ()
    if status:
        sql, params = sql + " WHERE status = ?", (status,)
    with get_connection() as conn:
        return conn.execute(sql, params).fetchone()[0]


def test_dry_run_logs_digest_and_writes_no_alert_log(unconfigured_notifiers, caplog, capsys):
    _seed_due_soon()
    with caplog.at_level(logging.INFO, logger="app.alerts"):
        stats = dispatch_alerts(today=date(2026, 10, 10), dry_run=True)
    msgs = _messages(caplog, "app.alerts.dispatcher", logging.INFO)
    email_msgs = [m for m in msgs if "channel=email" in m]
    sms_msgs = [m for m in msgs if "channel=sms" in m]
    assert len(email_msgs) == 1 and "audit@example.it" in email_msgs[0] and "Revisione estintori" in email_msgs[0]
    assert len(sms_msgs) == 1 and "+390000000000" in sms_msgs[0]
    assert stats["sent_email"] >= 1 and stats["sent_sms"] >= 1
    assert _alert_log_rows() == 0
    assert capsys.readouterr().out == ""


def test_dispatch_unconfigured_counts_simulated_never_sent(unconfigured_notifiers):
    _seed_due_soon()
    stats = dispatch_alerts(today=date(2026, 10, 10), dry_run=False)
    assert stats["simulated"] >= 2
    assert stats["sent_email"] == 0 and stats["sent_sms"] == 0
    assert _alert_log_rows("sent") == 0


def test_unconfigured_smtp_and_sms_simulation_logs_no_recipient_or_body_at_info(unconfigured_notifiers, caplog, capsys):
    body = "CORPO-RISERVATO-DEL-MESSAGGIO"
    with caplog.at_level(logging.INFO, logger="app.alerts.notifiers"):
        SmtpEmailNotifier().send("a@example.it", "Oggetto", body)
        TwilioSmsNotifier().send("+391111111111", "Titolo", body)
    info = _messages(caplog, "app.alerts.notifiers", logging.INFO)
    assert len(info) == 2
    assert "channel=email" in info[0] and "Oggetto" in info[0]
    assert "channel=sms" in info[1] and "Titolo" in info[1]
    joined = " ".join(info)
    assert "a@example.it" not in joined and "+391111111111" not in joined and body not in joined
    assert capsys.readouterr().out == ""


def test_simulation_recipient_and_body_are_available_at_debug_only(unconfigured_notifiers, caplog):
    with caplog.at_level(logging.DEBUG, logger="app.alerts.notifiers"):
        SmtpEmailNotifier().send("a@example.it", "Oggetto", "CORPO-DEBUG")
        TwilioSmsNotifier().send("+391111111111", "Titolo", "SMS-DEBUG")
    debug = " ".join(_messages(caplog, "app.alerts.notifiers", logging.DEBUG))
    assert "a@example.it" in debug and "CORPO-DEBUG" in debug
    assert "+391111111111" in debug and "SMS-DEBUG" in debug


def test_add_recipient_failure_logs_exception_and_is_refused(caplog):
    class Locked:
        def add(self, channel, address, *, tenant_id=None):
            raise sqlite3.OperationalError("database is locked")

    ctx = build_default_context(with_jobs=False)
    ctx = dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, recipients=Locked()))
    with caplog.at_level(logging.ERROR, logger="app.services.alerts"):
        with pytest.raises(InvalidRecipient):
            alerts_service.add_recipient(ctx, "email", "x@example.it")
    errors = [r for r in caplog.records if r.name == "app.services.alerts" and r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info is not None
    assert "x@example.it" not in errors[0].getMessage()  # no recipient address in the log line


def test_alerts_cli_logs_summary_and_prints_nothing(monkeypatch, caplog, capsys, restore_app_logger):
    monkeypatch.setattr(sys, "argv", ["run", "--dry-run", "--today", "2026-10-10"])
    with caplog.at_level(logging.INFO, logger="app.alerts"):
        alerts_run.main()
    msgs = _messages(caplog, "app.alerts.run", logging.INFO)
    assert any("2026-10-10" in m for m in msgs)
    assert any("results" in m.lower() for m in msgs)
    assert capsys.readouterr().out == ""


def test_alerts_cli_module_entry_logs_to_stderr(tmp_path):
    """Real entry path `python -m app.alerts.run`: there `__name__` is "__main__", not "app.alerts.run"."""
    import os
    import subprocess
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    env = {**os.environ, "ASSISTANT_DB_PATH": str(tmp_path / "cli.db"), "LOG_LEVEL": "INFO"}
    res = subprocess.run(
        [sys.executable, "-m", "app.alerts.run", "--dry-run", "--today", "2026-10-10"],
        cwd=str(root), env=env, capture_output=True, text=True, timeout=120,
    )
    assert res.returncode == 0, res.stderr
    assert "scanner_start" in res.stderr and "date=2026-10-10" in res.stderr
    assert "scanner_results" in res.stderr and "scanner_done" in res.stderr
    assert res.stdout == ""
