# ADR 0003: Background jobs (`worker/`), job status endpoints and the `JobRepository`

- Date: 2026-12-02
- Status: accepted (decisions confirmed with the user on 2026-12-02)

## Context
ADR 0002 left the API synchronous: upload (read, chunk, embed, index) and extraction (one model call per document and
schema) run inside the request. Long documents and batches make those requests last minutes. Phase 2 needs
non-blocking submission with polling, and the state of a job must survive a restart of the API or of a worker.

Constraints that shape it:
- `api/` and `app/services/` may not import Celery, and `api/` may not import `worker/` (CLAUDE.md §3; layering tests).
- The services are synchronous, keyed by `document_id`, and write repositories only on the calling thread
  (`app/services/CLAUDE.md`). They must not change.
- Ingestion mints a fresh `document_id` per run, so it is not idempotent: an automatic retry would index the file twice.
- ADR-009 (`DECISIONS.md`) requires an outbox and a distributed lock before alert dispatch runs under Celery, so dispatch
  is out of scope here.
- Every table, repository call and queue message carries `tenant_id` (CLAUDE.md §5).
- A single-company on-prem install must run without Redis.

## Decision
A **job** is one row in a new tenant-scoped `jobs` table (`JobRepository`, `app/storage/`). Its lifecycle is
`queued -> running -> succeeded | failed`; a terminal job never changes. These statuses are unrelated to `FieldStatus`
(which is untouched).

- **Kinds:** `ingest_document`, `extract_manual`, `extract_pipeline`. Each calls the existing service
  (`ingest_document`, `run_manual_extraction`, `run_pipeline_extraction`) unchanged. There is no dispatch kind.
- **Submission** (`app/services/jobs.py`): validate first (reviewer present, documents live, route known, queue
  configured), then create the row, stage the upload bytes, enqueue. A request refused by those checks creates nothing
  (no row, no staged file). Once the row exists, a failure leaves a `failed` row (never no row): if the queue refuses the
  job, the row is `failed` / `queue_unavailable`, the staged file is removed and the caller gets a 503; if staging itself
  fails (disk full, bad path), the row is `failed` / `staging_failed`, nothing is enqueued and the original error
  propagates, so the caller gets a generic 500 (a server fault, not a broker outage). Every submit needs `X-Reviewer-ID`: it is stored as `requested_by` and becomes the reviewer and
  owner of the work, so a missing reviewer never fails late.
- **Execution** (`jobs.run_job`): claims the job with one compare-and-set (`queued -> running`); a duplicate delivery or an
  expired job finds it already claimed and does nothing. It rebuilds the context from the stored row (tenant,
  requested_by), runs the service, stores the result or the error, and removes the staged file in a `finally`. It never
  raises for a failing job. Known service errors keep their stable code (the same strings as the API table); anything
  else is `internal_error` with a generic message and the traceback in the log only.
- **No automatic retry.** A worker that dies mid-job leaves the row `running`; the next read finds a stale heartbeat
  (`JOB_STALE_SECONDS`, default 900) and marks it `failed` / `worker_lost`. A job that waits in the queue longer than
  `JOB_QUEUE_TTL_SECONDS` (default 3600) becomes `failed` / `expired`. The client resubmits.
- **Progress** is `progress_done / progress_total` taken from the services' own callbacks (documents for extraction; a 0-100
  scale for the steps of an ingestion). It is advisory: a failed progress write is logged, never fatal. Each write is also
  the heartbeat.
- **Queue port** (`JobQueue`, `app/services/ports.py`): `enqueue(job_id, tenant_id)` with the tenant already resolved. The
  message carries nothing else (no bytes, no reviewer): the worker reads everything from the row.
  - `sync`: runs the job inside `enqueue` (offline tests).
  - `thread` (default): a small in-process thread pool for single-node installs without Redis.
  - `celery`: `worker/queue.py` sends a JSON task to Redis; `worker/tasks.py` runs `jobs.run_job`. Loaded lazily by
    `bootstrap.py` (`importlib`) only when `JOB_BACKEND=celery`, so nothing outside `worker/` imports Celery.
    An unknown `JOB_BACKEND`, or `celery` without `CELERY_BROKER_URL`, is a startup error, never a fallback.
- **Upload staging** (`UploadStaging`, `app/services/staging.py`): the file bytes are copied to
  `JOB_STAGING_DIR/<tenant>/<job_id>.bin` (default `data/job_staging`) because the worker is another process. The tenant
  and job ids are validated against path traversal. The file is deleted when the job reaches a terminal state, when
  submission fails and when a job expires. API and workers must share the directory (one node or a shared volume).
- **API** (`api/routers/jobs.py`): `POST /v1/jobs/ingestion` (multipart), `POST /v1/jobs/extraction/manual`,
  `POST /v1/jobs/extraction/pipeline` answer `202` with the job and a `Location` header; `GET /v1/jobs/{id}` and
  `GET /v1/jobs` (tenant-scoped, newest first). The ingestion upload goes through the same two-layer size cap as
  `POST /v1/documents`. Another tenant's job is a 404. Visibility is tenant-wide (like documents and deadlines).
  Job errors are part of the job (`error.code`, `error.message`); a failed job is still a 200 on GET.
- **Dependencies (approved 2026-12-02):** `celery` and `redis`, pinned in `requirements.txt`. Only `worker/` imports them.

## Consequences
- The synchronous endpoints and every service keep their contract; jobs are an additive transport.
- A document is never ingested twice by redelivery (compare-and-set) and a crash is reported, not retried silently.
- Invariants: tenancy (row, repository calls, message), identity (`document_id` in params and results, `job_id` for the
  job), field statuses and public signatures unchanged, Principle 1 (a job moves and stores results, it computes
  nothing), Principle 2 (repository writes stay on the thread that runs `run_job`), Principle 4 (scoped connections, one
  statement per state change, tests on `isolated_database`), Principle 5 (alerts untouched).
- Known limits:
  - A worker that finishes after its job was expired cannot record the result (the job stays `failed`); the document it
    created exists. This is logged (`job_result_lost`). Keep `JOB_STALE_SECONDS` above the longest single model call.
  - With the `thread` backend a restart loses queued and running jobs; they turn `failed` (`worker_lost` / `expired`) on
    the next read, after their timeout. Use Celery for anything that must survive a restart of the API process.
  - Chroma's persistent client is not designed for several writing processes: run the Celery worker with
    concurrency 1 (`celery -A worker.celery_app worker -c 1`; on Windows add `-P solo`) until the vector store moves to a
    server (Postgres step).
  - Staged uploads need a filesystem shared by API and workers; object storage replaces it with Postgres.
  - Headers stay unauthenticated claims (ADR 0002): anyone in a tenant can read that tenant's jobs.
  - A real Redis round trip is not exercised by the offline suite; `worker/CLAUDE.md` lists the manual smoke test.

## Alternatives considered
- Make the existing endpoints asynchronous: breaks clients and the 201 contract; rejected.
- Celery task retries: would double-ingest (new `document_id` per run); rejected.
- Store the upload as a BLOB in `jobs`: no shared filesystem needed, but up to 25 MiB per row in the WAL; rejected for now.
- Celery result backend for state: loses the tenant-scoped, restart-proof record and ties status to Redis; rejected.
- Statically import the Celery queue in `api/` or `bootstrap.py`: breaks the layering rule (api / services stay free of `worker/`).

## Addendum (2026-12-08): worker concurrency
With `DATABASE_URL` the worker runs 2 jobs at once by default (`CELERY_WORKER_CONCURRENCY`, ADR 0011).
