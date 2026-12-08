"""The Celery application. `celery -A worker.celery_app worker` serves it (on Windows add `-P solo`).

Built on import, and it needs `CELERY_BROKER_URL` (for example `redis://localhost:6379/0`): there is no default broker, so a
missing URL is a clear startup error. Creating the app opens no connection.

Settings that matter (ADR 0003):
- JSON only, in and out: a message in any other format is refused, never executed.
- `acks_late` + `reject_on_worker_lost`: a message is acknowledged after the job ran, so a killed worker's job is
  redelivered; `jobs.run_job` claims a job with a compare-and-set, so a redelivery cannot run the work twice.
- No result backend (`task_ignore_result`): job state and errors live in the tenant-scoped `jobs` table.
- `worker_concurrency` is `CELERY_WORKER_CONCURRENCY` (ADR 0011): 2 by default with `DATABASE_URL`, 1 without it
  (Chroma's persistent client is not built for several writing processes). `prefetch=1`: a job waits in the broker,
  not in a busy worker. `worker/tasks.py` refuses a command-line option that goes past the limit.
- The beat schedule (ADR 0012) holds the daily alert dispatch at `ALERT_DISPATCH_TIME` (UTC) and is empty without it.
  `result_expires=None` keeps beat from adding a clean-up task for a result backend that does not exist.
"""
from __future__ import annotations

import os
from typing import Any, Dict, Optional

from celery import Celery
from celery.schedules import crontab

from app.services.worker_settings import get_alert_dispatch_time, get_celery_worker_concurrency

TASK_NAME = "worker.run_job"
ALERT_TASK_NAME = "worker.dispatch_alerts"
ALERT_EXPIRES_SECONDS = 12 * 3600            # a dispatch nobody took by then is dropped: the next day's covers it
QUEUE_NAME = "jobs"
BROKER_ENV = "CELERY_BROKER_URL"


def broker_url(value: Optional[str] = None) -> str:
    """The broker URL: the argument, else `CELERY_BROKER_URL`. Missing or blank raises (no default broker)."""
    url = os.getenv(BROKER_ENV) if value is None else value
    if url is None or not url.strip():
        raise RuntimeError(f"{BROKER_ENV} is not set: give the broker URL, e.g. redis://localhost:6379/0")
    return url


def _beat_schedule() -> Dict[str, Any]:
    when = get_alert_dispatch_time()
    if when is None:
        return {}
    return {"dispatch-alerts-daily": {"task": ALERT_TASK_NAME, "schedule": crontab(hour=when[0], minute=when[1]),
                                      "options": {"queue": QUEUE_NAME, "expires": ALERT_EXPIRES_SECONDS}}}


def create_celery_app(url: Optional[str] = None) -> Celery:
    # `include`: the worker command imports only this module, so the app names the module that registers the task
    application = Celery("document_platform", broker=broker_url(url), include=["worker.tasks"])
    application.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        task_ignore_result=True,
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        task_default_queue=QUEUE_NAME,
        task_publish_retry=True,
        task_publish_retry_policy={"max_retries": 2, "interval_start": 0, "interval_step": 0.5, "interval_max": 1.5},
        broker_connection_timeout=3,
        broker_connection_retry_on_startup=True,
        worker_prefetch_multiplier=1,
        worker_concurrency=get_celery_worker_concurrency(),
        worker_hijack_root_logger=False,            # keep the `app` logger configured by `configure_logging()`
        timezone="UTC",
        beat_schedule=_beat_schedule(),
        result_expires=None,
    )
    return application


app = create_celery_app()
