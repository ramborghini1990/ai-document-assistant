"""`CeleryJobQueue`: the producer side. The API process (or any process with `JOB_BACKEND=celery`) hands a job to Redis.

The message is the job id and the tenant id and nothing else: the worker reads the kind, the parameters and the requester
from the stored job, so a message can never widen what a job does. This module does not import the Celery app until a
queue is built, so importing it needs no broker URL.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from app.services.errors import JobsUnavailable

logger = logging.getLogger(__name__)


class CeleryJobQueue:
    def __init__(self, celery_app: Optional[Any] = None) -> None:
        if celery_app is None:
            from worker.celery_app import app as default_app, broker_url
            broker_url()                              # the module may be cached: still refuse a start without a URL
            celery_app = default_app
        self._app = celery_app

    def enqueue(self, job_id: str, tenant_id: str) -> None:
        from worker.celery_app import QUEUE_NAME, TASK_NAME
        try:
            self._app.send_task(TASK_NAME, args=[job_id, tenant_id], queue=QUEUE_NAME)
        except Exception as exc:  # noqa: BLE001 - any broker or connection error: the job was not handed over
            logger.error("celery_enqueue_failed job_id=%s", job_id, exc_info=True)
            raise JobsUnavailable("Coda dei lavori non disponibile.") from exc
