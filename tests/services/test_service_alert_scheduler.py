"""The unattended run for every tenant (ADR 0012): each tenant gets only its own deadlines, one failure stops none of the
others, and nothing but the scheduler reads the tenant list."""
import ast
import dataclasses
import logging
import sys
from pathlib import Path

import pytest

from app.alerts import run as cli
from app.alerts.notifiers import SmtpEmailNotifier
from app.services import alerts
from app.storage.connection import connection
from app.storage.sqlite_tenants import SqliteTenantDirectory

ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.fixture(autouse=True)
def channels(monkeypatch):
    for var in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")


@pytest.fixture
def sctx(ctx):
    return dataclasses.replace(ctx, tenants=SqliteTenantDirectory())


@pytest.fixture
def mail(monkeypatch):
    sent = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, subject, body: sent.append((to, body)))
    return sent


def _tenant(ctx, tenant, address, description):
    scoped = dataclasses.replace(ctx, tenant_id=tenant)
    scoped.repos.deadlines.upsert(f"dl-{tenant}", "iso_14001", "personnel_training", "data_scadenza_rinnovo",
                                  description, "2026-12-05", [7], tenant_id=tenant)
    alerts.add_recipient(scoped, "email", address)


def _two_tenants(ctx):
    _tenant(ctx, "alfa", "qualita@alfa.it", "Scadenza di alfa")
    _tenant(ctx, "beta", "qualita@beta.it", "Scadenza di beta")


def _statuses():
    with connection() as conn:
        return [tuple(r) for r in conn.execute("SELECT tenant_id, status FROM alert_log ORDER BY tenant_id")]


@pytest.mark.offline
def test_all_tenants_sends_each_tenant_only_its_own_deadlines(sctx, mail):
    _two_tenants(sctx)
    outcomes = alerts.dispatch_all_tenants(sctx, dry_run=False)
    assert [(o.tenant_id, o.stats["sent_email"], o.failed) for o in outcomes] == [("alfa", 1, False), ("beta", 1, False)]
    (to_alfa, body_alfa), (to_beta, body_beta) = mail
    assert (to_alfa, to_beta) == ("qualita@alfa.it", "qualita@beta.it")
    assert "di beta" not in body_alfa and "di alfa" not in body_beta
    assert _statuses() == [("alfa", "sent"), ("beta", "sent")]
    assert [o.stats["sent_email"] for o in alerts.dispatch_all_tenants(sctx, dry_run=False)] == [0, 0]
    assert len(mail) == 2


@pytest.mark.offline
def test_all_tenants_dry_run_writes_nothing(sctx, monkeypatch):
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda *a: pytest.fail("a message left"))
    _two_tenants(sctx)
    assert [o.stats["sent_email"] for o in alerts.dispatch_all_tenants(sctx, dry_run=True)] == [1, 1]
    assert _statuses() == []


def _snapshots():
    with connection() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT tenant_id, taken_on, active_count FROM kpi_snapshots ORDER BY tenant_id")]


@pytest.mark.offline
def test_a_real_run_records_one_kpi_snapshot_per_tenant(sctx, mail):
    _two_tenants(sctx)
    alerts.dispatch_all_tenants(sctx, dry_run=False)
    assert _snapshots() == [("alfa", "2026-12-02", 1), ("beta", "2026-12-02", 1)]


@pytest.mark.offline
def test_a_dry_run_or_a_run_told_not_to_records_no_snapshot(sctx, mail):
    _two_tenants(sctx)
    alerts.dispatch_all_tenants(sctx, dry_run=True)
    alerts.dispatch_all_tenants(sctx, dry_run=False, record_kpis=False)
    assert _snapshots() == []


@pytest.mark.offline
def test_the_one_tenant_run_follows_the_same_snapshot_rule(sctx, mail):
    _two_tenants(sctx)
    alfa = dataclasses.replace(sctx, tenant_id="alfa")
    alerts.scheduled_dispatch(alfa, dry_run=True)
    alerts.scheduled_dispatch(alfa, dry_run=False, record_kpis=False)
    assert _snapshots() == []
    alerts.scheduled_dispatch(alfa, dry_run=False)
    assert _snapshots() == [("alfa", "2026-12-02", 1)]


@pytest.mark.offline
def test_a_snapshot_failure_does_not_stop_or_fail_the_alerts(sctx, mail, caplog):
    _two_tenants(sctx)

    class Broken:
        def record(self, *args, **kwargs):
            raise OSError("store unavailable")

    broken = dataclasses.replace(sctx, repos=dataclasses.replace(sctx.repos, kpis=Broken()))
    outcomes = alerts.dispatch_all_tenants(broken, dry_run=False)
    assert [(o.tenant_id, o.stats["sent_email"], o.failed) for o in outcomes] == [("alfa", 1, False), ("beta", 1, False)]
    assert caplog.text.count("kpi_snapshot_failed") == 2


@pytest.mark.offline
def test_one_failing_tenant_does_not_stop_the_others(sctx, mail, caplog):
    _two_tenants(sctx)
    recipients = sctx.repos.recipients

    class BrokenForAlfa:
        def __getattr__(self, name):
            return getattr(recipients, name)

        def list_active(self, channel=None, *, tenant_id=None):
            if tenant_id == "alfa":
                raise OSError("store unavailable")
            return recipients.list_active(channel, tenant_id=tenant_id)

    broken = dataclasses.replace(sctx, repos=dataclasses.replace(sctx.repos, recipients=BrokenForAlfa()))
    with caplog.at_level(logging.ERROR, logger="app"):
        outcomes = alerts.dispatch_all_tenants(broken, dry_run=False)
    assert [(o.tenant_id, o.failed) for o in outcomes] == [("alfa", True), ("beta", False)]
    assert [to for to, _ in mail] == ["qualita@beta.it"]
    assert any("tenant=alfa" in r.getMessage() for r in caplog.records)


@pytest.mark.offline
def test_a_context_without_a_tenant_directory_cannot_run_for_all(ctx):
    with pytest.raises(RuntimeError, match="tenant directory"):
        alerts.dispatch_all_tenants(ctx, dry_run=True)


@pytest.mark.offline
def test_only_the_scheduled_run_reads_the_tenant_list():
    """The one cross-tenant answer that names tenants must not reach a request handler or the UI."""
    callers = []
    for folder in ("app", "api", "worker"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(function, ast.FunctionDef):
                    callers += [(path.relative_to(ROOT).as_posix(), function.name, node.func.attr)
                                for node in ast.walk(function)
                                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                                and node.func.attr in ("tenants_with_active_deadlines", "dispatch_all_tenants")]
    assert sorted(callers) == [
        ("app/alerts/run.py", "_run_all_tenants", "dispatch_all_tenants"),
        ("app/services/alerts.py", "dispatch_all_tenants", "tenants_with_active_deadlines"),
        ("worker/tasks.py", "dispatch_alerts_task", "dispatch_all_tenants")]


# ----------------------------------------------------------------------------- the command
def _cli(monkeypatch, *arguments):
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.setattr(sys, "argv", ["run", *arguments])
    cli.main()


@pytest.mark.offline
def test_cli_all_tenants_runs_every_tenant(sctx, mail, monkeypatch, caplog):
    _two_tenants(sctx)
    with caplog.at_level(logging.INFO, logger="app"):
        _cli(monkeypatch, "--all-tenants", "--today", "2026-12-02")
    assert [to for to, _ in mail] == ["qualita@alfa.it", "qualita@beta.it"]
    text = caplog.text
    assert "tenant=alfa" in text and "tenant=beta" in text and "tenants=2 failed=0" in text
    assert "deadlines_skipped_other_tenants" not in text


@pytest.mark.offline
@pytest.mark.parametrize("scope,tenants", [(("--all-tenants",), ["alfa", "beta"]), (("--tenant", "beta"), ["beta"])])
def test_cli_run_records_snapshots_for_the_tenants_it_serves(sctx, mail, monkeypatch, scope, tenants):
    _two_tenants(sctx)
    _cli(monkeypatch, *scope)
    assert [row[0] for row in _snapshots()] == tenants


@pytest.mark.offline
@pytest.mark.parametrize("arguments", [("--all-tenants", "--today", "2026-12-02"), ("--tenant", "beta", "--today", "2026-12-02"),
                                       ("--all-tenants", "--dry-run"), ("--tenant", "beta", "--dry-run")])
def test_cli_with_a_chosen_date_or_dry_run_records_no_snapshot(sctx, mail, monkeypatch, arguments):
    """`--today` is a test override: today's counts must never be filed under a chosen month."""
    _two_tenants(sctx)
    _cli(monkeypatch, *arguments)
    assert _snapshots() == []


@pytest.mark.offline
def test_cli_all_tenants_and_tenant_are_exclusive(monkeypatch, capsys):
    monkeypatch.setattr(cli, "ensure_schema", lambda: pytest.fail("the run started"))
    with pytest.raises(SystemExit) as stop:
        _cli(monkeypatch, "--all-tenants", "--tenant", "alfa")
    assert stop.value.code == 2 and "--all-tenants" in capsys.readouterr().err


@pytest.mark.offline
def test_cli_exits_non_zero_when_a_tenant_fails(sctx, monkeypatch, caplog):
    _two_tenants(sctx)

    def broken(ctx, *, dry_run, record_kpis):
        raise OSError("store unavailable")

    monkeypatch.setattr(alerts, "scheduled_dispatch", broken)
    with caplog.at_level(logging.INFO, logger="app"), pytest.raises(SystemExit) as stop:
        _cli(monkeypatch, "--all-tenants", "--today", "2026-12-02")
    assert stop.value.code == 1 and "tenants=2 failed=2" in caplog.text
