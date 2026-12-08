# ADR 0011: Concurrent writers and more than one job per worker

- Date: 2026-12-08
- Status: accepted (plan and open questions confirmed with the user on 2026-12-08)

## Context
The API, the UI and the worker write the same PostgreSQL database, and ADR 0003 / 0006 / 0008 kept the Celery worker at
one job because raising it had not been examined. Examining it found check-then-write gaps that exist with one worker
too, because the other two processes write at the same time:

| # | Gap | Effect |
|---|---|---|
| R1 | `review.save_review_rows`: version check, second read and writes in separate transactions | A second reviewer silently reverts the first; the audit trail does not record the revert (reproduced) |
| R2 | Re-extraction: audit read, then `save_result` | A review saved in between is overwritten with no audit event (reproduced) |
| R3 | `_persist_batch`: one removed document raised out of the loop | Results not saved yet were lost |
| R4 | `sync_deadlines` against document removal | Deadlines of a removed document could be reactivated, and then emailed |
| R5 | Two `sync_deadlines`, each one transaction per row | An older read finishing last restored old due dates |

Found safe: job claim, progress, finish and expiry (one conditional `UPDATE` each, ADR 0003) and the vector writes
(document row locks in one order plus an advisory lock per tenant and model, ADR 0008).

## Decision
Writes that depend on what was read are **compare-and-set transactions in the repository**; services read once, build,
write, and on a refusal either report it or rebuild from a fresh read.

- `ExtractionRepository.replace_results`: each write names the result its caller read. The document rows are locked (in
  id order), every stored result is compared with the expected one, then the audit events and results are written
  together. Any mismatch raises `ResultConflict` and writes nothing. The comparison is of content: no new column, no
  DDL, no migration.
- `DeadlineRepository.sync_documents`: the same for the deadline registry of some uploads, compared against the
  extraction results the deadlines were built from.
- `DocumentRepository.mark_removed` also deactivates the document's deadlines in its transaction.
- SQLite takes its write lock first (`BEGIN IMMEDIATE`), so both backends behave the same.
- Services: review answers `StaleGrid` (nothing written). Re-extraction and eviction rebuild the audit and retry
  (`SAVE_ATTEMPTS` = 3) without calling the model again; a document removed, still changing, or holding new edits that a
  blank reviewer may not discard becomes that document's error and the others are saved. Deadline sync rebuilds and retries, then raises `StaleGrid`.
- **`CELERY_WORKER_CONCURRENCY`**: default 2 with `DATABASE_URL`, 1 without it. Above 1 without `DATABASE_URL`, or a bad
  value, stops the start; so do `-c` and `--autoscale` past the limit (`worker_init`, which must raise `SystemExit`
  because Celery only logs an ordinary exception of a signal handler). The main worker process sets the schema up
  before the pool forks. Compose no longer passes `-c`.

## Consequences
- The audit event and the result it describes are one transaction. This replaces "audit first, a crash may over-report"
  (ADR 0001): an edit can now be neither lost nor over-reported. The "check and write are two steps" limit of ADR 0002
  is closed.
- Behavior changes: a `DeadlineIdConflict` now rolls back the whole sync (earlier upserts used to stay);
  `POST /v1/deadlines/sync` and the UI save can answer `stale_grid` when records change under them.
- Invariants: field statuses, calculations, schemas, public signatures (CLAUDE.md §5) and the API error codes are
  unchanged; every new method takes `tenant_id` and runs in `tenant_session` (ADR 0010); each is one transaction on one
  connection.
- Connections: every job process has its own pool of up to `DB_POOL_MAX_SIZE` (10). Keep the sum over all processes
  below the server's `max_connections`.

## Limits that remain
- **Alert dispatch** from two processes can send the same message twice, and the second `sent` entry is refused and
  logged as `failed`. Next step: outbox and per-tenant scheduler (ADR-009). Celery does not dispatch, so more jobs do
  not make it worse.
- **Heartbeat** only moves on progress: one document slower than `JOB_STALE_SECONDS` is reported `worker_lost` while it
  still runs. Parallel jobs reach the model quota sooner (up to 3 calls per job) and wait longer.
- Two extractions of the same document both call the model; the last write wins (edits stay audited).
- The Streamlit grid does not hold the version it was drawn from: a change between drawing and saving is not detected.
  The compare-and-set covers the save itself.
- Clearing the whole registry while a sync or a document removal runs can end in a PostgreSQL deadlock error for one of
  them (it takes no document lock), and a sync that runs after the clearing reactivates its deadlines. Not covered by a
  test.
- Vector inserts of one tenant and model are serialised (embedding calls are not).
- A document is listed before its vectors are stored; chat refuses it until then (unchanged, ADR 0008).
- Not tested: several worker containers or hosts, concurrency above 2 under load, real model calls in parallel.

## Verification
- Offline (part of `python check_health.py`): `tests/services/test_service_concurrency.py` (forced interleavings),
  `tests/storage_contract/test_contract_atomic_writes.py`, `tests/worker/test_worker_concurrency.py`.
- Live (opt-in, `TEST_DATABASE_URL`): `tests/storage_contract/test_live_concurrency.py` and the whole contract suite, on
  `pgvector/pgvector:pg16`. Without the document row lock, 5 of the 9 concurrency tests fail.
- A temporary stress run (3 x 400 schema setups against 8 writers) produced no deadlock: setting the schema up in the
  parent process is a precaution, not a fix of an observed failure.
- Manual container smoke test: a prefork worker with 2 processes ran 12 jobs (unsupported file type, no model call)
  with no error; without `DATABASE_URL` it started with 1 and refused `-c 4`, `--autoscale` and
  `CELERY_WORKER_CONCURRENCY=4`.

## Alternatives considered
- A lock held by the service across its read and write: needs a second connection while one is held (a pool of one
  would block) and keeps a lock open during model calls.
- `SERIALIZABLE` isolation: the job compare-and-set updates rely on `READ COMMITTED`, and every writer would need retry
  handling.
- A version column on `extraction_results`: needs DDL and migration changes for what the content already says.
- Concurrency 1 plus several worker containers: the races are between processes, so it hides nothing.
