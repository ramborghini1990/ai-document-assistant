"""Alerts service: recipient rules moved out of the UI, and the dispatch safeguards (AGENTS.md Principle 5)."""
import dataclasses
import sqlite3
import sys

import pytest

from app.alerts import dispatcher, store
from app.alerts import run as cli
from app.alerts.notifiers import SmtpEmailNotifier
from app.services import alerts
from app.services.errors import DispatchBlocked, InvalidRecipient
from app.storage.connection import connection
from app.storage.protocols import StoredDeadline


def _deadline(ctx, due="2026-12-05"):                       # 3 days after the injected "today" (2026-12-02)
    ctx.repos.deadlines.upsert("d1", "iso_14001", "personnel_training", "data_scadenza_rinnovo", "Rinnovo corso",
                               due, [7, 30], tenant_id=ctx.tenant_id)


def _log_rows():
    with connection() as conn:
        return [dict(r) for r in conn.execute("SELECT channel, status FROM alert_log")]


@pytest.fixture(autouse=True)
def no_channel_configured(monkeypatch):
    for var in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM"):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.offline
@pytest.mark.parametrize("channel,address", [
    ("email", ""), ("email", "   "), ("email", "senza-chiocciola.it"), ("email", "a@b"), ("sms", "12345"),
    ("sms", "   "), ("fax", "a@b.it")])
def test_invalid_recipients_are_rejected_and_nothing_is_stored(ctx, channel, address):
    with pytest.raises(InvalidRecipient):
        alerts.add_recipient(ctx, channel, address)
    assert alerts.list_recipients(ctx) == []


@pytest.mark.offline
def test_recipients_can_be_added_removed_and_cleared(ctx):
    alerts.add_recipient(ctx, "email", "  qualita@azienda.it ")
    alerts.add_recipient(ctx, "sms", "+393331234567")
    listed = alerts.list_recipients(ctx)
    assert [(r["channel"], r["address"]) for r in listed] == [("email", "qualita@azienda.it"), ("sms", "+393331234567")]
    assert alerts.remove_recipient(ctx, listed[0]["id"]) is True and alerts.remove_recipient(ctx, listed[0]["id"]) is False
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")                       # re-adding reactivates the same pair
    assert len(alerts.list_recipients(ctx)) == 2
    assert alerts.clear_recipients(ctx) == 2 and alerts.list_recipients(ctx) == []


@pytest.mark.offline
def test_notifier_status_lists_missing_settings_and_never_secret_values(monkeypatch):
    status = {s.name: s for s in alerts.notifier_status()}
    assert status["Email"].configured is False and status["Email"].missing_settings == ("SMTP_HOST",)
    assert status["SMS"].configured is False and status["SMS"].missing_settings
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    monkeypatch.setenv("SMTP_PASSWORD", "hunter2")
    after = {s.name: s for s in alerts.notifier_status()}
    assert after["Email"].configured is True and after["Email"].missing_settings == ()
    assert "hunter2" not in repr(after) and "smtp.interno.example" not in repr(after)


@pytest.mark.offline
def test_a_live_send_is_refused_with_the_blockers_when_nothing_can_go_out(ctx):
    with pytest.raises(DispatchBlocked) as blocked:
        alerts.send_alerts(ctx)                                            # no deadline, no recipient
    assert blocked.value.blockers and "Invio non eseguito" in str(blocked.value)
    assert _log_rows() == []


@pytest.mark.offline
def test_an_unconfigured_channel_never_logs_sent(ctx):
    _deadline(ctx)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    with pytest.raises(DispatchBlocked, match="non configurato"):
        alerts.send_alerts(ctx)
    assert _log_rows() == []                                              # Principle 5: no 'sent' without a send


@pytest.mark.offline
def test_dry_run_counts_the_pending_messages_and_writes_nothing(ctx):
    _deadline(ctx)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    result = alerts.simulate_dispatch(ctx)
    assert result.dry_run is True and result.stats["sent_email"] == 1 and result.errors == ()
    assert _log_rows() == []


@pytest.mark.offline
def test_live_send_when_configured_logs_sent_once(ctx, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, recipient, subject, body: None)
    _deadline(ctx)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    assert alerts.readiness(ctx).can_send is True
    result = alerts.send_alerts(ctx)
    assert result.dry_run is False and result.stats["sent_email"] == 1 and result.errors == ()
    assert _log_rows() == [{"channel": "email", "status": "sent"}]
    with pytest.raises(DispatchBlocked, match="già inviati"):              # nothing new to send the second time
        alerts.send_alerts(ctx)


@pytest.mark.offline
def test_failed_sends_come_back_as_messages_and_are_logged_failed_not_sent(ctx, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")

    def boom(self, recipient, subject, body):
        raise OSError("connessione rifiutata")

    monkeypatch.setattr(SmtpEmailNotifier, "send", boom)
    _deadline(ctx)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    result = alerts.send_alerts(ctx)
    assert result.stats["failed"] == 1 and result.stats["sent_email"] == 0
    assert len(result.errors) == 1 and "connessione rifiutata" in result.errors[0]
    assert _log_rows() == [{"channel": "email", "status": "failed"}]


# ----------------------------------------------------------------------------- where the deadlines come from (ADR 0004)
class _OneDeadline:
    """A deadline store that is not the SQLite table, as in PostgreSQL mode."""

    def list_active(self, *, tenant_id=None):
        return [StoredDeadline(deadline_id="remote-1", tenant_id="default", module_id="iso_14001",
                               schema_name="personnel_training", field_name="data_scadenza_rinnovo",
                               description="Rinnovo remoto", due_date="2026-12-05", thresholds=(7, 30), active=True,
                               created_at="2026-12-01T00:00:00+00:00")]


def _remote(ctx):
    return dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, deadlines=_OneDeadline()))


@pytest.mark.offline
def test_readiness_and_dispatch_read_the_deadlines_through_the_repository(ctx, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    sent = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, recipient, subject, body: sent.append(body))
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    remote = _remote(ctx)
    assert alerts.readiness(remote).n_deadlines == 1 and alerts.simulate_dispatch(remote).stats["sent_email"] == 1
    assert alerts.send_alerts(remote).stats["sent_email"] == 1 and "Rinnovo remoto" in sent[0]
    assert _log_rows() == [{"channel": "email", "status": "sent"}]


def _their_deadline(other_tenant):
    other_tenant.repos.deadlines.upsert("segreto-1", "iso_14001", "personnel_training", "data_scadenza_rinnovo",
                                        "Scadenza riservata", "2026-12-05", [7], tenant_id=other_tenant.tenant_id)


@pytest.mark.offline
def test_each_tenant_dispatches_only_its_deadlines_to_its_recipients(ctx, other_tenant, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    sent = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, subject, body: sent.append((to, body)))
    _deadline(ctx)
    _their_deadline(other_tenant)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    alerts.add_recipient(other_tenant, "email", "loro@altra.it")
    assert alerts.send_alerts(ctx).stats["sent_email"] == 1
    assert [to for to, _ in sent] == ["qualita@azienda.it"] and "riservata" not in sent[0][1]
    assert alerts.readiness(other_tenant).pending == 1                    # our log entry is not theirs
    assert alerts.send_alerts(other_tenant).stats["sent_email"] == 1
    assert sent[1][0] == "loro@altra.it" and "Rinnovo corso" not in sent[1][1]
    assert [r["address"] for r in alerts.list_recipients(ctx)] == ["qualita@azienda.it"]


@pytest.mark.offline
def test_a_tenant_without_recipients_never_borrows_the_default_ones(ctx, other_tenant, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda *a: pytest.fail("a message left"))
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    _their_deadline(other_tenant)
    with pytest.raises(DispatchBlocked, match="Nessun destinatario"):
        alerts.send_alerts(other_tenant)
    assert alerts.scheduled_dispatch(other_tenant, dry_run=False)["sent_email"] == 0
    assert _log_rows() == []


@pytest.mark.offline
def test_the_dispatcher_cannot_run_without_explicit_inputs():
    """No default source: a missing input is a caller bug, never "nothing to send" read from somewhere else."""
    inputs = {"deadlines": [], "recipients": [], "ledger": object()}
    for call in (dispatcher.check_dispatch_readiness, dispatcher.dispatch_alerts):
        for missing in inputs:
            with pytest.raises(TypeError, match=missing):
                call(**{k: v for k, v in inputs.items() if k != missing})
    assert dispatcher.dispatch_alerts(dry_run=True, **inputs)["sent_email"] == 0


@pytest.mark.offline
def test_the_cli_dispatches_the_repository_deadlines(ctx, monkeypatch, caplog):
    _deadline(ctx)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(store, "get_active_deadlines", lambda: pytest.fail("the legacy read was used"))
    monkeypatch.setattr(sys, "argv", ["run", "--dry-run", "--today", "2026-12-02"])
    with caplog.at_level("INFO", logger="app"):
        cli.main()
    assert "'sent_email': 1" in caplog.text and _log_rows() == []


def _run_cli(monkeypatch, caplog, *extra):
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run", "--dry-run", "--today", "2026-12-02", *extra])
    with caplog.at_level("INFO", logger="app"):
        cli.main()
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.offline
def test_the_cli_warns_with_a_count_when_other_tenants_deadlines_are_skipped(ctx, other_tenant, monkeypatch, caplog):
    _deadline(ctx)
    other_tenant.repos.deadlines.upsert("segreto-1", "iso_14001", "personnel_training", "data_scadenza_rinnovo",
                                        "Scadenza riservata", "2026-12-05", [7], tenant_id=other_tenant.tenant_id)
    (warning,) = _run_cli(monkeypatch, caplog)
    assert warning.startswith("deadlines_skipped_other_tenants count=1")
    assert "riservata" not in caplog.text and "segreto-1" not in caplog.text and "tenant-b" not in caplog.text


@pytest.mark.offline
def test_the_cli_runs_only_the_named_tenant(ctx, other_tenant, monkeypatch, caplog):
    _deadline(ctx)
    _their_deadline(other_tenant)
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    alerts.add_recipient(other_tenant, "email", "loro@altra.it")
    (warning,) = _run_cli(monkeypatch, caplog, "--tenant", "tenant-b")
    assert warning.startswith("deadlines_skipped_other_tenants count=1")
    assert "tenant=tenant-b" in caplog.text and "'sent_email': 1" in caplog.text
    assert "loro@altra.it" in caplog.text and "qualita@azienda.it" not in caplog.text


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "   "])
def test_a_blank_cli_tenant_is_refused_before_anything_runs(monkeypatch, capsys, value):
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(cli, "ensure_schema", lambda: pytest.fail("the run started"))
    monkeypatch.setattr(sys, "argv", ["run", "--tenant", value])
    with pytest.raises(SystemExit) as stop:
        cli.main()
    assert stop.value.code == 2 and "--tenant" in capsys.readouterr().err


@pytest.mark.offline
def test_the_cli_does_not_warn_when_nothing_is_skipped(ctx, monkeypatch, caplog):
    _deadline(ctx)
    assert _run_cli(monkeypatch, caplog) == []


# ----------------------------------------------------------------------------- recipient store (characterization)
@pytest.mark.offline
def test_readding_a_recipient_keeps_its_id(ctx):
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    (first,) = alerts.list_recipients(ctx)
    alerts.remove_recipient(ctx, first["id"])
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    assert [r["id"] for r in alerts.list_recipients(ctx)] == [first["id"]]


@pytest.mark.offline
def test_a_recipient_store_failure_is_invalid_recipient_and_logs_no_address(ctx, caplog):
    class Locked:
        def add(self, channel, address, *, tenant_id=None):
            raise sqlite3.OperationalError("database is locked")

    broken = dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, recipients=Locked()))
    with caplog.at_level("ERROR", logger="app"):
        with pytest.raises(InvalidRecipient, match="Impossibile salvare"):
            alerts.add_recipient(broken, "email", "riservato@azienda.it")
    assert [r for r in caplog.records if r.levelname == "ERROR"]
    assert all("riservato@azienda.it" not in r.getMessage() for r in caplog.records)


@pytest.mark.offline
def test_a_blank_recipient_id_removes_nothing(ctx):
    alerts.add_recipient(ctx, "email", "qualita@azienda.it")
    assert alerts.remove_recipient(ctx, "  ") is False and len(alerts.list_recipients(ctx)) == 1
