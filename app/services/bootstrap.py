"""Composition root: wires the real repositories and the legacy model / vector adapters.

The UI (and later FastAPI `deps.py`) call `ensure_schema()` on every start and build the context once.
"""
from __future__ import annotations

import dataclasses
import functools
import importlib
from typing import Callable, List

from app.alerts.store import ensure_alert_tables
from app.config import (get_database_url, get_job_backend, get_job_queue_ttl_seconds, get_job_stale_seconds,
                        get_job_staging_dir)
from app.database.database import init_db
from app.services.adapters import (ChromaVectorIndex, GeminiAnswerGenerator, GeminiEmbedder, LegacyDocumentLoader,
                                   LegacyExtractor)
from app.services.context import ServiceContext
from app.services.job_queues import InlineJobQueue
from app.services.ports import JobQueue
from app.services.staging import FilesystemStaging
from app.storage.factory import build_repositories
from app.storage.pg_schema import ensure_postgres_tables
from app.storage.schema import ensure_storage_tables


@functools.lru_cache(maxsize=None)
def _ensure_postgres_once(url: str) -> None:
    """The UI ensures the schema on every rerun: run the PostgreSQL DDL once per process (a failure is not cached)."""
    ensure_postgres_tables()


def ensure_schema() -> None:
    """Idempotent. The SQLite file always holds the installation-wide legacy tables (conversations, messages, company
    profile, alert recipients, alert log). The repositories live in the backend `DATABASE_URL` selects: SQLite (this
    also stamps rows written by the legacy writers with the default tenant) or PostgreSQL."""
    init_db()
    ensure_alert_tables()
    url = get_database_url()
    if url is None:
        ensure_storage_tables()
    else:
        _ensure_postgres_once(url)


def build_job_queue(backend: str, context: Callable[[], ServiceContext]) -> JobQueue:
    """The queue for `JOB_BACKEND`. `context` returns the finished process-wide context (the in-process queues run jobs
    with it). The Celery backend lives in `worker/` and is loaded only here, by name, so `app/services` and `api` never
    import `worker` or `celery` statically (ADR 0003)."""
    if backend == "sync":
        return InlineJobQueue(context, threaded=False)
    if backend == "thread":
        return InlineJobQueue(context, threaded=True)
    if backend == "celery":
        try:
            module = importlib.import_module("worker.queue")
        except ModuleNotFoundError as exc:
            raise RuntimeError("JOB_BACKEND=celery needs the `worker` package and its dependencies "
                               "(pip install -r requirements.txt).") from exc
        queue: JobQueue = module.CeleryJobQueue()
        return queue
    raise ValueError(f"unknown job backend {backend!r}")


def build_default_context(*, with_jobs: bool = True) -> ServiceContext:
    """The context has no user yet: call `.for_user(user_id)` once the session has one. Background jobs are wired from
    `JOB_BACKEND`, `JOB_STAGING_DIR`, `JOB_STALE_SECONDS` and `JOB_QUEUE_TTL_SECONDS` (a bad value stops the start);
    `with_jobs=False` builds no queue, for entry points that submit nothing."""
    holder: List[ServiceContext] = []
    base = ServiceContext(
        repos=build_repositories(),
        loader=LegacyDocumentLoader(),
        embedder=GeminiEmbedder(),
        index=ChromaVectorIndex(),
        answers=GeminiAnswerGenerator(),
        extract_fn=LegacyExtractor(),
        staging=FilesystemStaging(get_job_staging_dir()),
        job_stale_seconds=get_job_stale_seconds(),
        job_queue_ttl_seconds=get_job_queue_ttl_seconds(),
    )
    if not with_jobs:
        return base
    full = dataclasses.replace(base, jobs=build_job_queue(get_job_backend(), lambda: holder[0]))
    holder.append(full)
    return full
