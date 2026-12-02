"""In-process `JobQueue` implementations (ADR 0003): no broker, no extra process.

- `threaded=False` (`JOB_BACKEND=sync`): `enqueue` runs the job before it returns. Deterministic, for tests.
- `threaded=True` (`JOB_BACKEND=thread`, the default): a small thread pool in the API process, for single-node installs
  without Redis. A restart of the process loses queued and running jobs; they turn `failed` on the next read.

The queue does not hold a context: it asks `context()` for the process-wide one when a job starts and runs the job in the
tenant named by the message. `run_job` never raises for a failing job, so nothing a job does can escape `enqueue`.
"""
from __future__ import annotations

import dataclasses
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from app.services.context import ServiceContext
from app.services.errors import JobsUnavailable
from app.services.jobs import run_job

logger = logging.getLogger(__name__)


class InlineJobQueue:
    def __init__(self, context: Callable[[], ServiceContext], *, threaded: bool = False, max_workers: int = 2) -> None:
        self._context = context
        self._threaded = threaded
        self._max_workers = max_workers
        self._pool: Optional[ThreadPoolExecutor] = None
        self._stopped = False
        self._lock = threading.Lock()

    def enqueue(self, job_id: str, tenant_id: str) -> None:
        if not self._threaded:
            self._run(job_id, tenant_id)
            return
        with self._lock:
            if self._stopped:
                raise JobsUnavailable("La coda dei lavori è stata fermata.")
            if self._pool is None:
                self._pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="job")
            pool = self._pool
        try:
            pool.submit(self._run, job_id, tenant_id)
        except RuntimeError as exc:                      # the pool was shut down between the check and the submit
            raise JobsUnavailable("La coda dei lavori è stata fermata.") from exc

    def shutdown(self, wait: bool = True) -> None:
        """Refuse new jobs and (when `wait`) let the running and queued ones finish."""
        with self._lock:
            self._stopped = True
            pool, self._pool = self._pool, None
        if pool is not None:
            pool.shutdown(wait=wait)

    def _run(self, job_id: str, tenant_id: str) -> None:
        try:
            run_job(dataclasses.replace(self._context(), tenant_id=tenant_id), job_id)
        except Exception:  # noqa: BLE001 - e.g. an unknown id: log it, never kill the pool or the caller
            logger.error("job_not_runnable job_id=%s tenant_id=%s", job_id, tenant_id, exc_info=True)
