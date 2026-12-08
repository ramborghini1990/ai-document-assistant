"""No message goes out twice (ADR 0012): the dispatch claims every delivery before it sends. Interleavings are forced,
so two runs meet exactly where they would collide."""
import dataclasses
import logging
from datetime import datetime, timedelta, timezone

import pytest

from app.alerts.notifiers import SmtpEmailNotifier, TwilioSmsNotifier
from app.config import get_alert_claim_timeout_seconds
from app.domain.alerts import AlertKey, DeliveryState
from app.services import alerts
from app.services.errors import DispatchBlocked
from app.storage.connection import connection
from app.storage.factory import build_sqlite_repositories

ADDRESS = "qualita@azienda.it"
PHONE = "+393331234567"
TIMEOUT = 900


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 2, 8, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class Crash(BaseException):
    """The process dies in the middle of a send: nothing after it runs."""


@pytest.fixture(autouse=True)
def channels(monkeypatch):
    for var in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def actx(ctx, clock):
    return dataclasses.replace(ctx, repos=build_sqlite_repositories(clock), alert_claim_timeout_seconds=TIMEOUT)


@pytest.fixture
def mail(monkeypatch):
    """Every message that left, as `(recipient, body)`."""
    sent = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, subject, body: sent.append((to, body)))
    return sent


def _deadline(ctx, deadline_id="d1", description="Rinnovo corso"):
    ctx.repos.deadlines.upsert(deadline_id, "iso_14001", "personnel_training", "data_scadenza_rinnovo", description,
                               "2026-12-05", [7, 30], tenant_id=ctx.tenant_id)


def _setup(ctx, *deadline_ids):
    for deadline_id in deadline_ids or ("d1",):
        _deadline(ctx, deadline_id, f"Rinnovo {deadline_id}")
    alerts.add_recipient(ctx, "email", ADDRESS)


def _rows(table="alert_outbox"):
    with connection() as conn:
        return [dict(r) for r in conn.execute(f"SELECT deadline_id, recipient, status FROM {table} ORDER BY rowid")]


def _statuses(table="alert_outbox"):
    return [r["status"] for r in _rows(table)]


def _run(ctx):
    return alerts.scheduled_dispatch(ctx, dry_run=False)


# ----------------------------------------------------------------------------- two runs
@pytest.mark.offline
def test_a_second_dispatch_during_a_send_sends_nothing(actx, monkeypatch):
    _setup(actx)
    sent, during = [], []

    def send(self, to, subject, body):
        sent.append(to)
        if len(sent) == 1:
            during.append(_run(actx))                           # a second run while the first message is on its way

    monkeypatch.setattr(SmtpEmailNotifier, "send", send)
    first = _run(actx)
    assert sent == [ADDRESS] and first["sent_email"] == 1
    assert during[0]["sent_email"] == 0 and during[0]["skipped"] == 1 and during[0]["failed"] == 0
    assert _statuses() == ["sent"] and _statuses("alert_log") == ["sent"]


@pytest.mark.offline
def test_two_runs_never_put_one_alert_in_two_digests(actx, mail):
    _setup(actx, "d1", "d2")
    outbox = actx.repos.outbox

    class Raced:
        """Another run takes `d1` after this one read what is open and before it claims."""

        def __getattr__(self, name):
            return getattr(outbox, name)

        def claim(self, keys, **kwargs):
            outbox.claim([k for k in keys if k.deadline_id == "d1"], **kwargs)
            return outbox.claim(keys, **kwargs)

    raced = dataclasses.replace(actx, repos=dataclasses.replace(actx.repos, outbox=Raced()))
    stats = _run(raced)
    assert stats["sent_email"] == 1 and stats["skipped"] == 1
    ((_, body),) = mail
    assert "Rinnovo d2" in body and "Rinnovo d1" not in body
    assert [(r["deadline_id"], r["status"]) for r in _rows()] == [("d1", "sending"), ("d2", "sent")]


@pytest.mark.offline
def test_two_runs_never_send_one_sms_twice(actx, monkeypatch):
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "t")
    monkeypatch.setenv("TWILIO_FROM", "+390000000")
    _deadline(actx)
    alerts.add_recipient(actx, "sms", PHONE)
    sent = []

    def send(self, to, subject, body):
        sent.append(to)
        if len(sent) == 1:
            assert _run(actx)["sent_sms"] == 0

    monkeypatch.setattr(TwilioSmsNotifier, "send", send)
    assert _run(actx)["sent_sms"] == 1 and sent == [PHONE]


@pytest.mark.offline
def test_every_due_message_is_queued_before_the_first_one_leaves(actx, monkeypatch):
    _setup(actx)
    alerts.add_recipient(actx, "email", "seconda@azienda.it")
    seen = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, subject, body: seen.append(_statuses()))
    _run(actx)
    assert seen[0] == ["sending", "pending"] and seen[1] == ["sent", "sending"]


# ----------------------------------------------------------------------------- a send that never reports back
@pytest.mark.offline
def test_a_crashed_send_is_marked_unknown_with_a_warning_and_never_repeated(actx, clock, monkeypatch, caplog):
    _setup(actx)

    def die(self, to, subject, body):
        raise Crash()

    monkeypatch.setattr(SmtpEmailNotifier, "send", die)
    with pytest.raises(Crash):
        _run(actx)
    assert _statuses() == ["sending"] and _statuses("alert_log") == []

    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda *a: pytest.fail("the message was sent again"))
    clock.advance(TIMEOUT - 1)
    assert _run(actx)["skipped"] == 1 and _statuses() == ["sending"]       # it may still be running
    clock.advance(2)
    with caplog.at_level(logging.WARNING, logger="app.alerts"):
        stats = _run(actx)
    assert stats["sent_email"] == 0 and stats["skipped"] == 1
    assert _statuses() == ["unknown"] and _statuses("alert_log") == ["unknown"]
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("unknown" in w and "d1" in w for w in warnings) and ADDRESS not in " ".join(warnings)

    caplog.clear()
    clock.advance(10 * TIMEOUT)
    with caplog.at_level(logging.WARNING, logger="app.alerts"):
        assert _run(actx)["sent_email"] == 0                               # still reported, never repeated
    assert any("alert_deliveries_unknown count=1" in r.getMessage() for r in caplog.records)


@pytest.mark.offline
def test_a_manual_send_settles_an_abandoned_claim_without_repeating_it(actx, clock, monkeypatch):
    _setup(actx)

    def die(self, to, subject, body):
        raise Crash()

    monkeypatch.setattr(SmtpEmailNotifier, "send", die)
    with pytest.raises(Crash):
        _run(actx)
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda *a: pytest.fail("the message was sent again"))
    clock.advance(TIMEOUT + 1)
    assert alerts.send_alerts(actx).stats["sent_email"] == 0 and _statuses() == ["unknown"]
    with pytest.raises(DispatchBlocked, match="esito sconosciuto"):
        alerts.send_alerts(actx)


@pytest.mark.offline
def test_a_log_failure_after_a_send_never_resends(actx, clock, mail):
    _setup(actx)
    outbox = actx.repos.outbox

    class Unwritable:
        def __getattr__(self, name):
            return getattr(outbox, name)

        def finish(self, *args, **kwargs):
            raise OSError("database is gone")

    broken = dataclasses.replace(actx, repos=dataclasses.replace(actx.repos, outbox=Unwritable()))
    result = alerts.send_alerts(broken)
    assert result.stats["sent_email"] == 1 and result.stats["failed"] == 0      # it did leave
    (error,) = result.errors
    assert ADDRESS in error and "non registrato" in error
    assert _statuses() == ["sending"] and _statuses("alert_log") == []          # never logged as failed
    for seconds in (0, TIMEOUT + 1):
        clock.advance(seconds)
        assert _run(actx)["sent_email"] == 0
    assert len(mail) == 1


@pytest.mark.offline
def test_a_failed_send_is_tried_again_by_the_next_run(actx, monkeypatch):
    _setup(actx)

    def boom(self, to, subject, body):
        raise OSError("connessione rifiutata")

    monkeypatch.setattr(SmtpEmailNotifier, "send", boom)
    assert _run(actx)["failed"] == 1 and _statuses() == ["failed"]
    sent = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, subject, body: sent.append(to))
    assert _run(actx)["sent_email"] == 1 and sent == [ADDRESS]
    assert _statuses() == ["sent"] and _statuses("alert_log") == ["failed", "sent"]


# ----------------------------------------------------------------------------- what is never written or sent
@pytest.mark.offline
def test_a_dry_run_creates_no_outbox_row(actx):
    _setup(actx)
    assert alerts.simulate_dispatch(actx).stats["sent_email"] == 1
    alerts.readiness(actx)
    assert _rows() == [] and _rows("alert_log") == []


@pytest.mark.offline
def test_an_unconfigured_channel_creates_no_outbox_row(actx, monkeypatch):
    monkeypatch.delenv("SMTP_HOST")
    _setup(actx)
    alerts.add_recipient(actx, "sms", PHONE)
    assert _run(actx)["simulated"] == 2
    assert _rows() == [] and _rows("alert_log") == []


@pytest.mark.offline
@pytest.mark.parametrize("remove", ["deadline", "recipient"])
def test_a_removed_deadline_or_recipient_is_not_sent_from_an_old_row(actx, monkeypatch, remove):
    _setup(actx)

    def boom(self, to, subject, body):
        raise OSError("connessione rifiutata")

    monkeypatch.setattr(SmtpEmailNotifier, "send", boom)
    _run(actx)                                                               # leaves a retryable row behind
    if remove == "deadline":
        actx.repos.deadlines.deactivate_all(tenant_id=actx.tenant_id)
    else:
        alerts.clear_recipients(actx)
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda *a: pytest.fail("a message left"))
    assert _run(actx)["sent_email"] == 0 and _statuses() == ["failed"]


@pytest.mark.offline
def test_a_delivery_released_between_the_read_and_the_claim_is_not_counted_as_skipped(actx, mail):
    _setup(actx)
    outbox = actx.repos.outbox

    class Released:
        """The key reads as claimed elsewhere, and is free again when this run claims it."""

        def __getattr__(self, name):
            return getattr(outbox, name)

        def unavailable(self, keys, **kwargs):
            return {k: DeliveryState.SENDING for k in keys}

    stats = _run(dataclasses.replace(actx, repos=dataclasses.replace(actx.repos, outbox=Released())))
    assert stats["sent_email"] == 1 and stats["skipped"] == 0 and len(mail) == 1


# ----------------------------------------------------------------------------- settings
@pytest.mark.offline
def test_the_claim_timeout_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("ALERT_CLAIM_TIMEOUT_SECONDS", raising=False)
    assert get_alert_claim_timeout_seconds() == 900
    monkeypatch.setenv("ALERT_CLAIM_TIMEOUT_SECONDS", "120")
    assert get_alert_claim_timeout_seconds() == 120
    for bad in ("", "0", "-5", "dieci"):
        monkeypatch.setenv("ALERT_CLAIM_TIMEOUT_SECONDS", bad)
        with pytest.raises(ValueError, match="ALERT_CLAIM_TIMEOUT_SECONDS"):
            get_alert_claim_timeout_seconds()


# ----------------------------------------------------------------------------- readiness
@pytest.mark.offline
def test_readiness_does_not_count_claimed_or_unknown_deliveries(actx, clock):
    _setup(actx, "d1", "d2")
    alerts.add_recipient(actx, "email", "seconda@azienda.it")
    assert alerts.readiness(actx).pending == 4
    outbox = actx.repos.outbox
    outbox.claim([AlertKey("d1", "2026-12-05", 7, "email", ADDRESS)], stale_after_seconds=TIMEOUT,
                 tenant_id=actx.tenant_id)
    ready = alerts.readiness(actx)
    assert ready.can_send and ready.pending == 3 and any("in corso" in w for w in ready.warnings)
    clock.advance(TIMEOUT + 1)
    outbox.claim([AlertKey("d1", "2026-12-05", 7, "email", ADDRESS)], stale_after_seconds=TIMEOUT,
                 tenant_id=actx.tenant_id)
    ready = alerts.readiness(actx)
    assert ready.pending == 3 and any("esito sconosciuto" in w for w in ready.warnings)
    assert alerts.simulate_dispatch(actx).stats["sent_email"] == 3
