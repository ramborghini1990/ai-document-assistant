"""Background-job transport (ADR 0003): Celery over Redis, a thin adapter over `app.services.jobs`.

Nothing is imported here on purpose: `worker.queue` (the producer the API process loads) must not pull in the Celery app,
and the Celery app must not be built before a broker URL is configured.
"""
