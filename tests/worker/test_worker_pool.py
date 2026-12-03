"""The connection pool in the Celery worker (ADR 0006): opened on first use in the process that runs jobs, never on
import, and closed on the worker's shutdown signals. No broker and no server."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent


@pytest.mark.offline
def test_importing_the_worker_opens_no_pool():
    code = "\n".join([
        f"import sys; sys.path.insert(0, {str(ROOT)!r})",
        "import worker.tasks",
        "from app.storage import pg_connection",
        "print(pg_connection._state, 'psycopg_pool' in sys.modules)",
    ])
    env = {**os.environ, "CELERY_BROKER_URL": "memory://", "DATABASE_URL": "postgresql://app@db.invalid/app"}
    res = subprocess.run([sys.executable, "-I", "-c", code], cwd=str(ROOT), capture_output=True, text=True, env=env)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "None False"


@pytest.mark.offline
def test_the_first_context_opens_the_pool_after_the_schema(worker_modules, monkeypatch, jctx):
    _, tasks = worker_modules
    order = []
    monkeypatch.setattr(tasks, "configure_logging", lambda: None)
    monkeypatch.setattr(tasks, "ensure_schema", lambda: order.append("schema"))
    monkeypatch.setattr(tasks, "open_database_pool", lambda: order.append("pool"))
    monkeypatch.setattr(tasks, "_factory", lambda: order.append("context") or jctx)
    monkeypatch.setattr(tasks, "_cache", [])
    tasks.get_context()
    tasks.get_context()
    assert order == ["schema", "pool", "context"]


@pytest.mark.offline
@pytest.mark.parametrize("signal_name", ["worker_process_shutdown", "worker_shutdown"])
def test_the_worker_shutdown_signals_close_the_pool(worker_modules, monkeypatch, jctx, signal_name):
    from celery import signals
    _, tasks = worker_modules
    closed = []
    monkeypatch.setattr(tasks, "shutdown_context", closed.append)
    monkeypatch.setattr(tasks, "_cache", [jctx])
    getattr(signals, signal_name).send(sender=None)
    assert closed == [jctx] and tasks._cache == []
