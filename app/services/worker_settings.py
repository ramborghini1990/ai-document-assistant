"""Settings of a background worker (ADR 0011, ADR 0012), for `worker/`, which reaches the application through services
only."""
from __future__ import annotations

from app.config import check_worker_concurrency, get_alert_dispatch_time, get_celery_worker_concurrency

__all__ = ["check_worker_concurrency", "get_alert_dispatch_time", "get_celery_worker_concurrency"]
