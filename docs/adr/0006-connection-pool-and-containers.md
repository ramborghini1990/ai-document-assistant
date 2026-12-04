# ADR 0006: PostgreSQL connection pool, Chroma server option and the container stack

- Date: 2026-12-03
- Status: accepted (Chroma server approved 2026-12-03)

## Context
ADR 0004 opened one PostgreSQL connection per unit of work. Phase 2 also needs a way to run the UI, the API and the
worker together. Those three processes all write the vector index, and Chroma's persistent client is not built for
several writing processes (ADR 0003).

## Decision

### Connection pool
- New dependency (approved): `psycopg-pool`, imported lazily and only in `app/storage/pg_connection.py`.
- Opt-in per process. `bootstrap.open_database_pool()` is called by the API lifespan, by the Celery worker on first use
  (so after a prefork fork) and by the Streamlit context. The command line tools (migration, alerts) and the tests do
  not call it and keep a direct connection per unit of work. `raw_connection()` is always direct.
- `connection()` keeps its contract: commit, or roll back on any error. READ COMMITTED is set on every new connection;
  each borrow is health checked; a connection whose rollback fails is closed and replaced.
- Never a silent fallback: a bad `DB_POOL_*` value or an unreachable server stops the start; a timeout, a changed
  `DATABASE_URL` or a pool inherited from another process raises. The URL and its password are removed from errors and
  from the `psycopg.pool` log messages.
- Settings: `DB_POOL_MIN_SIZE` (1), `DB_POOL_MAX_SIZE` (10), `DB_POOL_TIMEOUT_SECONDS` (10), per process.
- Shutdown: `bootstrap.shutdown_context()` first lets the in-process job queue finish, then closes the pool. The worker
  calls it on `worker_process_shutdown` / `worker_shutdown`; `atexit` closes a pool that is still open (Streamlit).

### Vector store location
- `CHROMA_SERVER_URL` (`http://host:port` or `https://host:port`) selects a Chroma server; unset keeps the local
  persistent client, so a single-process or local install does not change. A blank or malformed value, or a server that
  cannot be reached, raises. `get_chroma_collection` keeps its signature. No credentials are supported.

### Container stack
- One image (`python:3.12-slim`, non-root, `.dockerignore` as an allow list) for `ui`, `api` and `worker`; plus
  `postgres:16`, `redis:7-alpine` (append-only file) and `chromadb/chroma:1.5.9`, kept equal to the client pin.
- The stack runs with PostgreSQL, the Chroma server and the Celery backend. One named volume, `/data`, is shared by
  the three app processes for the SQLite file (still required, ADR 0004) and the job staging directory.
- `ui` and `worker` start after the API is healthy, so the first schema setup of the SQLite file does not race.
- Only the UI and API ports are published, on `127.0.0.1` unless `BIND_ADDRESS` says otherwise: neither has
  authentication. The database password is required, has no default and is passed as `PGPASSWORD`, not in the URL.

### Fix found while building the stack
`celery -A worker.celery_app worker` registered no task: nothing imported `worker.tasks`, so a real worker rejected
every job. The app now names it (`include=["worker.tasks"]`), and a test loads the app the way the command does.

## Consequences and limits
- Worker concurrency stays 1. A Chroma server removes the multi-process problem of the local client, but raising the
  concurrency or the number of workers has not been examined.
- `remove_document_from_chromadb` only logs a failed delete. With a server, a network failure during a removal leaves
  chunks behind (they are filtered out of chat by `document_id` scope, but they stay stored). Likewise
  `retrieve_relevant_chunks` answers a failed query with no results. Follow-up for both.
- Chroma collections still do not carry the tenant (ADR-012 gap, unchanged).
- Readiness (`/health/ready`) checks the database and the registry, not Chroma or Redis; each call lists the default
  tenant's documents.
- Alerts are not scheduled in the stack (ADR-009 needs an outbox before Celery dispatch).
- Not covered: TLS, authentication, backups, several hosts, an external PostgreSQL, and moving an existing local
  install (SQLite file and `chroma_data/`) into the volumes.
- Transitive Python dependencies and image digests are not pinned.
- Invariants: no field status, calculation, schema or public signature changes; no repository changes.

## Verification
- Offline (part of `python check_health.py`): `tests/test_storage_pg_pool.py`, `tests/test_vectorstore_server.py`,
  `tests/test_deploy_files.py`, `tests/api/test_api_lifespan.py`, `tests/worker/`. The deployment tests only read files.
- Live pool (opt-in, `TEST_DATABASE_URL`): the contract suite also runs through the pool (`postgres-pooled`), plus
  `tests/storage_contract/test_live_pool.py`. Executed on 2026-12-03 against `postgres:16` (16.16): 399 passed.
- Manual stack smoke test on 2026-12-03 (Docker Desktop, engine 29): all six services healthy; one ingestion job went
  API → Redis → worker and its result was read back (an unsupported file type, so no model call); vectors written in the
  `api` container were read in `worker` and `ui`; the UI script ran in its container without errors; a stop closed the
  pools cleanly; job row and vectors survived `down` and `up`. Not run: a successful ingestion or a chat answer, which
  need a real model key.

## Alternatives considered
- Pool created lazily on first use in every process: the tests and one-shot tools would carry it for no gain.
- Falling back to a direct connection when the pool cannot serve: hides an exhausted or broken pool.
- Sharing the `chroma_data` folder between containers: no code change, but writes of one process may not be visible to
  another and concurrent writers are unsupported.
- Putting the password into `DATABASE_URL`: special characters would need URL encoding, and the URL gets logged more
  easily.

## Addendum (2026-12-04): no Chroma server in the stack
ADR 0008 moves the vectors of PostgreSQL installs into the database: the stack has five services and the database image is
`pgvector/pgvector:pg16`. `CHROMA_SERVER_URL` remains for installs without `DATABASE_URL`. The two follow-ups about
swallowed delete and query failures and the missing tenant apply to Chroma mode only.
