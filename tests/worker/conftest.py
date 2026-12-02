"""Fixtures for the worker tests. No broker is ever contacted: the Celery app uses the in-memory transport, the queue
tests use a fake app, and the context is the usual fakes on the isolated SQLite database."""
import dataclasses
from datetime import datetime
from types import SimpleNamespace
from typing import Any, List, Tuple

import pytest

from app.database.database import create_user
from app.services.context import ServiceContext
from app.services.staging import FilesystemStaging
from app.storage.factory import build_sqlite_repositories
from fakes_support import (BytesLoader, FakeAnswers, FakeEmbedder, FakeExtractor, FakeIndex, ManualJobQueue)


@pytest.fixture
def fakes() -> SimpleNamespace:
    return SimpleNamespace(embedder=FakeEmbedder(), index=FakeIndex(), answers=FakeAnswers(), extractor=FakeExtractor())


@pytest.fixture
def queue() -> ManualJobQueue:
    return ManualJobQueue()


@pytest.fixture
def jctx(fakes: SimpleNamespace, queue: ManualJobQueue, tmp_path) -> ServiceContext:
    base = ServiceContext(repos=build_sqlite_repositories(), loader=BytesLoader(), embedder=fakes.embedder,
                          index=fakes.index, answers=fakes.answers, extract_fn=fakes.extractor,
                          now=lambda: datetime(2026, 12, 2, 10, 30, 0), jobs=queue,
                          staging=FilesystemStaging(tmp_path / "staging"))
    context = base.for_user(create_user())
    queue.bind(context)
    return context


class RecordingCeleryApp:
    """Stands in for the Celery app on the producer side: records `send_task` or raises like a dead broker."""

    def __init__(self) -> None:
        self.sent: List[Tuple[str, Any]] = []
        self.fail_with: Any = None

    def send_task(self, name: str, args: Any = None, kwargs: Any = None, **options: Any) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.sent.append((name, {"args": args, "kwargs": kwargs, **options}))


@pytest.fixture
def celery_app_double() -> RecordingCeleryApp:
    return RecordingCeleryApp()


@pytest.fixture
def worker_modules(monkeypatch):
    """`(worker.celery_app, worker.tasks)` imported with an in-memory broker URL (the module builds its app on import)."""
    monkeypatch.setenv("CELERY_BROKER_URL", "memory://")
    import worker.celery_app as celery_app
    import worker.tasks as tasks
    return celery_app, tasks


@pytest.fixture
def task_context(worker_modules, jctx, monkeypatch):
    """The task builds its context lazily; here the factory returns the test context (and the cache is reset)."""
    _, tasks = worker_modules
    monkeypatch.setattr(tasks, "_factory", lambda: dataclasses.replace(jctx, jobs=None))
    monkeypatch.setattr(tasks, "_cache", [])
    monkeypatch.setattr(tasks, "_prepare", lambda: None)
    return jctx
