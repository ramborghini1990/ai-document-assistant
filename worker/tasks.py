"""The Celery tasks: one call to `app.services.jobs.run_job` for a job, and one to
`app.services.alerts.dispatch_all_tenants` for the scheduled alerts (ADR 0012). No retry, no logic.

Before the pool starts, the main process checks the concurrency and sets the schema up (`prepare_worker`, ADR 0011). The
task builds the process-wide `ServiceContext` lazily on first use (connection pool opened in the process that runs the
jobs; closed on the worker's shutdown signals) and runs the job the message names in the tenant the message names. `run_job` records a failing job in its row and does not raise; a message for an
unknown job (or one of another tenant) is logged and dropped, because retrying it cannot help.
"""
from __future__ import annotations

import dataclasses
import logging
import threading
from typing import Any, Callable, List

from celery.signals import worker_init, worker_process_shutdown, worker_shutdown

from app.logging_config import configure_logging
from app.services import alerts, jobs
from app.services.bootstrap import build_default_context, ensure_schema, open_database_pool, shutdown_context
from app.services.context import ServiceContext
from app.services.errors import NotFound
from app.services.worker_settings import check_worker_concurrency
from worker.celery_app import ALERT_TASK_NAME, TASK_NAME, app

logger = logging.getLogger(__name__)

_factory: Callable[[], ServiceContext] = build_default_context
_cache: List[ServiceContext] = []
_lock = threading.Lock()


def prepare_worker(sender: Any, **_: object) -> None:
    """`worker_init`: in the main process, before any pool child exists. Refuses a concurrency the backend cannot take
    (`-c` and `--autoscale` override the setting) and sets the schema up once: forked children inherit that and run no
    DDL beside each other's writes. No connection stays open across the fork."""
    try:
        check_worker_concurrency(sender.concurrency, autoscale=sender.options.get("autoscale"))
    except ValueError as exc:
        raise SystemExit(str(exc)) from None            # Celery only logs an `Exception` raised by a signal handler
    configure_logging()
    ensure_schema()


worker_init.connect(prepare_worker, weak=False)


def _prepare() -> None:
    configure_logging()
    ensure_schema()
    open_database_pool()


def get_context() -> ServiceContext:
    with _lock:
        if not _cache:
            _prepare()
            _cache.append(_factory())
        return _cache[0]


def close_resources(**_: object) -> None:
    """A prefork child sends `worker_process_shutdown`; the solo pool runs jobs in the main process, which sends
    `worker_shutdown`. Closing where nothing was opened does nothing."""
    with _lock:
        context = _cache.pop() if _cache else None
    shutdown_context(context)


worker_process_shutdown.connect(close_resources, weak=False)
worker_shutdown.connect(close_resources, weak=False)


def run_job_task(job_id: str, tenant_id: str) -> None:
    try:
        jobs.run_job(dataclasses.replace(get_context(), tenant_id=tenant_id), job_id)
    except NotFound:
        logger.error("job_message_dropped job_id=%s tenant_id=%s", job_id, tenant_id)


run_job_celery = app.task(name=TASK_NAME, acks_late=True, max_retries=0)(run_job_task)


def dispatch_alerts_task() -> None:
    """Sent by beat, with no arguments. A redelivery is safe: every message is claimed before it is sent."""
    outcomes = alerts.dispatch_all_tenants(get_context(), dry_run=False)
    logger.info("alert_dispatch_done tenants=%d failed=%d", len(outcomes), sum(1 for o in outcomes if o.failed))


dispatch_alerts_celery = app.task(name=ALERT_TASK_NAME, acks_late=True, max_retries=0)(dispatch_alerts_task)
