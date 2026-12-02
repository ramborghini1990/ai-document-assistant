"""Alerts service: recipient rules moved out of the UI, and the dispatch safeguards (AGENTS.md Principle 5)."""
import pytest

from app.alerts.notifiers import SmtpEmailNotifier
from app.services import alerts
from app.services.errors import DispatchBlocked, InvalidRecipient
from app.storage.connection import connection


def _deadline(ctx, due="2026-12-05"):                       # 3 days after the injected "today" (2026-12-02)
    ctx.repos.deadlines.upsert("d1", "iso_14001", "personnel_training", "data_scadenza_rinnovo", "Rinnovo corso",
                               due, [7, 30])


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
def test_invalid_recipients_are_rejected_and_nothing_is_stored(channel, address):
    with pytest.raises(InvalidRecipient):
        alerts.add_recipient(channel, address)
    assert alerts.list_recipients() == []


@pytest.mark.offline
def test_recipients_can_be_added_removed_and_cleared():
    alerts.add_recipient("email", "  qualita@azienda.it ")
    alerts.add_recipient("sms", "+393331234567")
    listed = alerts.list_recipients()
    assert [(r["channel"], r["address"]) for r in listed] == [("email", "qualita@azienda.it"), ("sms", "+393331234567")]
    assert alerts.remove_recipient(listed[0]["id"]) is True and alerts.remove_recipient(listed[0]["id"]) is False
    alerts.add_recipient("email", "qualita@azienda.it")                       # re-adding reactivates the same pair
    assert len(alerts.list_recipients()) == 2
    assert alerts.clear_recipients() == 2 and alerts.list_recipients() == []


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
    alerts.add_recipient("email", "qualita@azienda.it")
    with pytest.raises(DispatchBlocked, match="non configurato"):
        alerts.send_alerts(ctx)
    assert _log_rows() == []                                              # Principle 5: no 'sent' without a send


@pytest.mark.offline
def test_dry_run_counts_the_pending_messages_and_writes_nothing(ctx):
    _deadline(ctx)
    alerts.add_recipient("email", "qualita@azienda.it")
    result = alerts.simulate_dispatch(ctx)
    assert result.dry_run is True and result.stats["sent_email"] == 1 and result.errors == ()
    assert _log_rows() == []


@pytest.mark.offline
def test_live_send_when_configured_logs_sent_once(ctx, monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, recipient, subject, body: None)
    _deadline(ctx)
    alerts.add_recipient("email", "qualita@azienda.it")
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
    alerts.add_recipient("email", "qualita@azienda.it")
    result = alerts.send_alerts(ctx)
    assert result.stats["failed"] == 1 and result.stats["sent_email"] == 0
    assert len(result.errors) == 1 and "connessione rifiutata" in result.errors[0]
    assert _log_rows() == [{"channel": "email", "status": "failed"}]
