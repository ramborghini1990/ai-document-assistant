"""Composition root: wires the real repositories and the model / vector adapters.

The UI (and later FastAPI `deps.py`) call `ensure_schema()` on every start and build the context once.
"""
from __future__ import annotations

import dataclasses
import functools
import importlib
import logging
from typing import Callable, List, Optional

from app.alerts.store import ensure_alert_tables
from app.config import (GEMINI_EMBEDDING_MODEL, get_alert_claim_timeout_seconds, get_database_url, get_job_backend,
                        get_job_queue_ttl_seconds, get_job_stale_seconds, get_job_staging_dir, is_chroma_server_set)
from app.database.database import init_db
from app.services.adapters import (ChromaVectorIndex, GeminiAnswerGenerator, GeminiEmbedder, LegacyDocumentLoader,
                                   LegacyExtractor, PgVectorIndex)
from app.services.context import ServiceContext
from app.services.job_queues import InlineJobQueue
from app.services.ports import Embedder, JobQueue, VectorIndex
from app.services.staging import FilesystemStaging
from app.storage.factory import build_repositories, build_tenant_directory
from app.storage.pg_connection import close_pool, open_pool
from app.storage.pg_schema import ensure_postgres_tables
from app.storage.pg_vectors import PostgresChunkStore
from app.storage.schema import ensure_storage_tables

logger = logging.getLogger(__name__)


@functools.lru_cache(maxsize=None)
def _ensure_postgres_once(url: str) -> None:
    """The UI ensures the schema on every rerun: run the PostgreSQL DDL once per process (a failure is not cached)."""
    ensure_postgres_tables()


def ensure_schema() -> None:
    """Idempotent. Prepares the backend `DATABASE_URL` selects: SQLite (the legacy base tables, then the storage tables,
    which also upgrades older layouts and stamps rows without a tenant) or PostgreSQL, which writes no SQLite file."""
    url = get_database_url()
    if url is None:
        init_db()
        ensure_alert_tables()
        ensure_storage_tables()
    else:
        _ensure_postgres_once(url)


def open_database_pool() -> None:
    """For the long-running processes (UI, API, worker), after `ensure_schema()` and in the process that serves: reuse
    PostgreSQL connections (ADR 0006). Nothing happens in SQLite mode. A bad `DB_POOL_*` value or an unreachable server
    stops the start. CLIs and tests do not call it."""
    open_pool()


def shutdown_context(context: Optional[ServiceContext]) -> None:
    """Orderly stop of a long-running process: let the in-process jobs finish (they still write), then close the pool.
    `context` is the process-wide one, or `None` when it was never built."""
    try:
        if context is not None and isinstance(context.jobs, InlineJobQueue):
            context.jobs.shutdown(wait=True)
    finally:
        close_pool()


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


def build_vector_index(embedder: Embedder) -> VectorIndex:
    """The index `DATABASE_URL` selects (ADR 0008): Chroma when unset, `pgvector` in that database when set. Building
    connects to nothing. `embedder` must produce vectors of `GEMINI_EMBEDDING_MODEL`."""
    if get_database_url() is None:
        return ChromaVectorIndex()
    if is_chroma_server_set():
        logger.warning("chroma_server_url_ignored: DATABASE_URL selects the pgvector index")
    return PgVectorIndex(PostgresChunkStore(), embedder, GEMINI_EMBEDDING_MODEL)


def build_default_context(*, with_jobs: bool = True) -> ServiceContext:
    """The context has no user yet: call `.for_user(user_id)` once the session has one. Background jobs are wired from
    `JOB_BACKEND`, `JOB_STAGING_DIR`, `JOB_STALE_SECONDS` and `JOB_QUEUE_TTL_SECONDS` (a bad value stops the start);
    `with_jobs=False` builds no queue, for entry points that submit nothing."""
    holder: List[ServiceContext] = []
    embedder = GeminiEmbedder()
    base = ServiceContext(
        repos=build_repositories(),
        loader=LegacyDocumentLoader(),
        embedder=embedder,
        index=build_vector_index(embedder),
        answers=GeminiAnswerGenerator(),
        extract_fn=LegacyExtractor(),
        staging=FilesystemStaging(get_job_staging_dir()),
        job_stale_seconds=get_job_stale_seconds(),
        job_queue_ttl_seconds=get_job_queue_ttl_seconds(),
        alert_claim_timeout_seconds=get_alert_claim_timeout_seconds(),
        tenants=build_tenant_directory(),
    )
    if not with_jobs:
        return base
    full = dataclasses.replace(base, jobs=build_job_queue(get_job_backend(), lambda: holder[0]))
    holder.append(full)
    return full
