"""How many jobs a worker runs at once (ADR 0011): one without `DATABASE_URL` (SQLite and Chroma's local store),
two by default with PostgreSQL. A setting or a command-line option the backend cannot take stops the start. No broker
is ever contacted."""
from types import SimpleNamespace

import pytest

from app.config import get_celery_worker_concurrency

POSTGRES = "postgresql://app@db.invalid:5432/app"             # never connected to


@pytest.mark.offline
@pytest.mark.parametrize("url,expected", [(None, 1), (POSTGRES, 2)])
def test_concurrency_defaults_to_1_on_sqlite_and_2_on_postgres(monkeypatch, url, expected):
    if url:
        monkeypatch.setenv("DATABASE_URL", url)
    assert get_celery_worker_concurrency() == expected


@pytest.mark.offline
def test_the_environment_overrides_the_default(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", POSTGRES)
    for value in ("1", "6"):
        monkeypatch.setenv("CELERY_WORKER_CONCURRENCY", value)
        assert get_celery_worker_concurrency() == int(value)
    monkeypatch.delenv("DATABASE_URL")
    monkeypatch.setenv("CELERY_WORKER_CONCURRENCY", "1")
    assert get_celery_worker_concurrency() == 1


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "  ", "0", "-1", "2.5", "auto"])
def test_blank_zero_or_non_numeric_concurrency_is_refused(monkeypatch, value):
    monkeypatch.setenv("DATABASE_URL", POSTGRES)
    monkeypatch.setenv("CELERY_WORKER_CONCURRENCY", value)
    with pytest.raises(ValueError, match="CELERY_WORKER_CONCURRENCY"):
        get_celery_worker_concurrency()


@pytest.mark.offline
def test_concurrency_above_1_without_database_url_is_refused(monkeypatch):
    monkeypatch.setenv("CELERY_WORKER_CONCURRENCY", "2")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        get_celery_worker_concurrency()


@pytest.mark.offline
def test_the_celery_app_takes_the_configured_concurrency(worker_modules, monkeypatch):
    celery_app, _ = worker_modules
    assert celery_app.create_celery_app("memory://").conf.worker_concurrency == 1
    monkeypatch.setenv("DATABASE_URL", POSTGRES)
    application = celery_app.create_celery_app("memory://")
    assert application.conf.worker_concurrency == 2 and application.conf.worker_prefetch_multiplier == 1


@pytest.mark.offline
@pytest.mark.parametrize("options", [{"concurrency": 4}, {"autoscale": "4,1"}])
def test_a_command_line_override_cannot_bypass_the_sqlite_limit(worker_modules, monkeypatch, options):
    """A real Celery worker object: Celery only logs an ordinary exception of a signal handler, so the guard must stop
    the start itself."""
    celery_app, tasks = worker_modules
    monkeypatch.setattr(tasks, "ensure_schema", lambda: pytest.fail("the worker went on starting"))
    with pytest.raises(SystemExit, match="DATABASE_URL"):
        celery_app.create_celery_app("memory://").WorkController(pool_cls="solo", **options)


@pytest.mark.offline
@pytest.mark.parametrize("url,concurrency", [(None, 1), (POSTGRES, 4)])
def test_worker_start_sets_the_schema_up_once_and_opens_no_pool(worker_modules, monkeypatch, url, concurrency):
    """In the main process, before the pool forks: the children inherit the done setup and no connection."""
    _, tasks = worker_modules
    if url:
        monkeypatch.setenv("DATABASE_URL", url)
    calls = []
    monkeypatch.setattr(tasks, "ensure_schema", lambda: calls.append("schema"))
    monkeypatch.setattr(tasks, "open_database_pool", lambda: pytest.fail("a pool would be shared across the fork"))
    monkeypatch.setattr(tasks, "configure_logging", lambda: None)
    tasks.prepare_worker(sender=SimpleNamespace(concurrency=concurrency, options={}))
    assert calls == ["schema"]


@pytest.mark.offline
def test_the_start_check_is_connected_to_the_worker_init_signal(worker_modules):
    from celery.signals import worker_init

    _, tasks = worker_modules
    assert any(receiver is tasks.prepare_worker for receiver in worker_init._live_receivers(None))
