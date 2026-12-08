"""The scheduled alert dispatch (ADR 0012): one task that calls one service, and a schedule that is empty until
`ALERT_DISPATCH_TIME` is set. No broker is contacted."""
import dataclasses
import logging

import pytest

from app.alerts.notifiers import SmtpEmailNotifier
from app.config import get_alert_dispatch_time
from app.services import alerts
from app.services.results import TenantDispatch
from app.storage.sqlite_tenants import SqliteTenantDirectory
from test_worker_celery import _run


@pytest.fixture(autouse=True)
def no_schedule(monkeypatch):
    monkeypatch.delenv("ALERT_DISPATCH_TIME", raising=False)


@pytest.mark.offline
def test_the_dispatch_task_is_one_service_call(task_context, worker_modules, monkeypatch, caplog):
    _, tasks = worker_modules
    calls = []

    def dispatch(ctx, *, dry_run):
        calls.append(dry_run)
        return (TenantDispatch("alfa", {"sent_email": 1}), TenantDispatch("beta", {}, failed=True))

    monkeypatch.setattr(alerts, "dispatch_all_tenants", dispatch)
    with caplog.at_level(logging.INFO, logger="worker"):
        assert tasks.dispatch_alerts_task() is None
    assert calls == [False] and "tenants=2 failed=1" in caplog.text


@pytest.mark.offline
def test_the_registered_task_sends_each_tenants_alerts(task_context, worker_modules, monkeypatch):
    _, tasks = worker_modules
    monkeypatch.setenv("SMTP_HOST", "smtp.interno.example")
    sent = []
    monkeypatch.setattr(SmtpEmailNotifier, "send", lambda self, to, subject, body: sent.append(to))
    context = dataclasses.replace(task_context, jobs=None, tenants=SqliteTenantDirectory())
    monkeypatch.setattr(tasks, "_factory", lambda: context)
    due = context.today().isoformat()
    for tenant in ("alfa", "beta"):
        context.repos.deadlines.upsert(f"dl-{tenant}", "m", "s", "f", "d", due, [7], tenant_id=tenant)
        context.repos.recipients.add("email", f"a@{tenant}.it", tenant_id=tenant)
    assert tasks.dispatch_alerts_celery.apply().successful()
    assert tasks.dispatch_alerts_celery.apply().successful()                 # a redelivery sends nothing again
    assert sent == ["a@alfa.it", "a@beta.it"]


@pytest.mark.offline
def test_the_dispatch_task_does_not_retry(worker_modules):
    celery_app, tasks = worker_modules
    task = celery_app.app.tasks[celery_app.ALERT_TASK_NAME]
    assert task.name == tasks.dispatch_alerts_celery.name == celery_app.ALERT_TASK_NAME
    assert task.max_retries == 0 and task.acks_late is True and not getattr(task, "autoretry_for", ())


@pytest.mark.offline
def test_the_worker_command_registers_the_dispatch_task():
    code = ("from celery.app.utils import find_app; app = find_app('worker.celery_app'); "
            "app.loader.import_default_modules(); app.finalize(); print('worker.dispatch_alerts' in app.tasks)")
    res = _run(code, {"CELERY_BROKER_URL": "memory://"})
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "True"


# ----------------------------------------------------------------------------- the schedule
def _beat_entries(app, tmp_path):
    """What `celery beat` really holds: its persistent scheduler adds entries of its own."""
    from celery.beat import PersistentScheduler

    scheduler = PersistentScheduler(app=app, schedule_filename=str(tmp_path / "beat"), lazy=False)
    try:
        return dict(scheduler.schedule)
    finally:
        scheduler.close()


@pytest.mark.offline
def test_no_schedule_without_alert_dispatch_time(worker_modules, tmp_path):
    celery_app, _ = worker_modules
    app = celery_app.create_celery_app("memory://")
    assert dict(app.conf.beat_schedule) == {} and _beat_entries(app, tmp_path) == {}


@pytest.mark.offline
def test_the_schedule_sends_the_task_once_a_day_at_the_configured_utc_time(worker_modules, monkeypatch, tmp_path):
    celery_app, _ = worker_modules
    monkeypatch.setenv("ALERT_DISPATCH_TIME", "06:05")
    app = celery_app.create_celery_app("memory://")
    ((_, entry),) = _beat_entries(app, tmp_path).items()
    assert entry.task == celery_app.ALERT_TASK_NAME and not entry.args and not entry.kwargs
    assert (entry.schedule.hour, entry.schedule.minute) == ({6}, {5})
    assert entry.options["queue"] == celery_app.QUEUE_NAME and entry.options["expires"] == 12 * 3600
    assert app.conf.timezone == "UTC"


@pytest.mark.offline
@pytest.mark.parametrize("value,expected", [(None, None), ("00:00", (0, 0)), ("23:59", (23, 59))])
def test_alert_dispatch_time_is_read_as_hours_and_minutes(monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv("ALERT_DISPATCH_TIME", value)
    assert get_alert_dispatch_time() == expected


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "  ", "7", "7:30", "24:00", "07:60", "07.30", " 07:30", "07:30:00", "mattina"])
def test_a_bad_alert_dispatch_time_stops_the_start(worker_modules, monkeypatch, value):
    celery_app, _ = worker_modules
    monkeypatch.setenv("ALERT_DISPATCH_TIME", value)
    with pytest.raises(ValueError, match="ALERT_DISPATCH_TIME"):
        celery_app.create_celery_app("memory://")
