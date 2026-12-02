"""The Celery task: one call to `app.services.jobs.run_job`. No retry, no logic.

The task builds the process-wide `ServiceContext` lazily on first use (schema ensured once) and runs the job the message
names in the tenant the message names. `run_job` records a failing job in its row and does not raise; a message for an
unknown job (or one of another tenant) is logged and dropped, because retrying it cannot help.
"""
from __future__ import annotations

import dataclasses
import logging
import threading
from typing import Callable, List

from app.logging_config import configure_logging
from app.services import jobs
from app.services.bootstrap import build_default_context, ensure_schema
from app.services.context import ServiceContext
from app.services.errors import NotFound
from worker.celery_app import TASK_NAME, app

logger = logging.getLogger(__name__)

_factory: Callable[[], ServiceContext] = build_default_context
_cache: List[ServiceContext] = []
_lock = threading.Lock()


def _prepare() -> None:
    configure_logging()
    ensure_schema()


def get_context() -> ServiceContext:
    with _lock:
        if not _cache:
            _prepare()
            _cache.append(_factory())
        return _cache[0]


def run_job_task(job_id: str, tenant_id: str) -> None:
    try:
        jobs.run_job(dataclasses.replace(get_context(), tenant_id=tenant_id), job_id)
    except NotFound:
        logger.error("job_message_dropped job_id=%s tenant_id=%s", job_id, tenant_id)


run_job_celery = app.task(name=TASK_NAME, acks_late=True, max_retries=0)(run_job_task)
