# worker — local rules

Loaded when Claude reads or edits files in this folder. `worker/` is the Celery transport for background jobs
(ADR 0003): a thin adapter over `app/services/jobs.py`, like `api/` is over the other services.

- Imports from `app`: `app.services.*` and `app.logging_config` only (a test scans them). Never a repository
  (`ctx.repos`), the vector index, a model, `sqlite3` or another `app.*` package. This is the **only** package that
  imports `celery`, `kombu` or `redis`; `api/` and `app/services/` reach it through the `JobQueue` port, and
  `app/services/bootstrap.py` loads `worker.queue` by name only when `JOB_BACKEND=celery`.
- A job task is one call to `jobs.run_job(ctx, job_id)` with the tenant of the message. No logic, no branching on the
  job kind, no retry (`max_retries=0`, no `autoretry_for`): ingestion mints a new `document_id` per run, so a retry would
  index the file twice. The job's failure is recorded in its row by `run_job`, which does not raise.
- A job message is `[job_id, tenant_id]` and nothing else, as JSON. Never put bytes, a reviewer, a path or parameters in
  it: the worker reads everything from the stored job. Never enable another serializer (no pickle).
- The scheduled task `worker.dispatch_alerts` (ADR 0012) is not a job: no arguments, one call to
  `alerts.dispatch_all_tenants`, no retry. `beat` sends it at `ALERT_DISPATCH_TIME` (UTC); the schedule is empty without
  it. A redelivery or a second beat is safe because every message is claimed before it is sent.
- `worker.celery_app` builds its app on import and needs `CELERY_BROKER_URL`; there is no default broker. `worker.queue`
  must stay importable without it and must not import the Celery app until a queue is built.
- Context: built lazily and once per process (`tasks.get_context`), schema ensured and connection pool opened once
  (ADR 0006), closed on `worker_process_shutdown` / `worker_shutdown`. Do not build it at import time.
- The app names its task module (`include=["worker.tasks"]`): the worker command imports only `worker.celery_app`.
  A new task module must be added there.
- Concurrency is `CELERY_WORKER_CONCURRENCY` (ADR 0011): 2 by default with `DATABASE_URL`, 1 without it (Chroma's local
  persistent client is not built for several writing processes); prefetch stays 1. `tasks.prepare_worker` (`worker_init`)
  refuses `-c` / `--autoscale` past that limit with `SystemExit` (Celery only logs other exceptions of a signal handler)
  and sets the schema up before the pool forks. It opens no pool: a connection must not cross the fork.
- Upload bytes come from `JOB_STAGING_DIR`, which the API and the workers must share (one node or a shared volume).
- Tests: `tests/worker/`. Never a real broker: the producer is tested against a recording double and the task runs eagerly
  or by a direct call. Every new task that takes a tenant needs a test that a wrong-tenant message touches nothing.

## Running it
```
set JOB_BACKEND=celery
set CELERY_BROKER_URL=redis://localhost:6379/0
set JOB_STAGING_DIR=<a directory both processes can reach>
uvicorn api.main:app                      # the producer
celery -A worker.celery_app worker        # the worker (on Windows add: -P solo)
celery -A worker.celery_app beat          # only for scheduled alerts: set ALERT_DISPATCH_TIME=HH:MM (UTC)
```
Without Redis (single node): leave `JOB_BACKEND` unset (`thread`) and run only `uvicorn api.main:app`.

## Manual smoke test (not covered by the offline suite)
1. Start Redis, the API and one worker as above, with a real `GEMINI_API_KEY`.
2. `POST /v1/jobs/ingestion` with a PDF and `X-Reviewer-ID`: expect `202`, a `Location` header and `status: queued`.
3. Poll `GET /v1/jobs/{id}` until `succeeded`; the `ingestion.document_id` appears in `GET /v1/documents`.
4. Stop the worker mid-job, wait `JOB_STALE_SECONDS`, poll again: expect `failed` / `worker_lost`.
5. Stop Redis and submit: expect `503 queue_unavailable` and a `failed` job row.

## Container stack (ADR 0006, ADR 0008, ADR 0012)
`docker compose up -d --build`, then: `docker compose ps` shows six healthy services; steps 2-3 above against
`127.0.0.1:8000`; the document is found by a question in the UI (`127.0.0.1:8501`), which proves the shared vector
store; `docker compose down` and `up -d` keep the data. The offline suite only reads the compose files.
