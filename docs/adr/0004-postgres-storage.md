# ADR 0004: PostgreSQL storage backend

- Date: 2026-12-03
- Status: accepted

## Context
Phase 2 needs a store that several API and worker processes can share. The repositories of ADR 0001 were SQLite
only. Tests must stay offline, and a single-machine install must keep working without a server.

## Decision
- `DATABASE_URL` selects the backend (`app.config.get_database_url()`, read per call). Unset means SQLite
  (`get_db_path()`). A blank or non-`postgresql://` value raises; the value is never put in an error message.
- PostgreSQL implementations (`app/storage/pg_*.py`) of the five repository Protocols, plus a `UserDirectory`
  Protocol (`repos.users`) implemented for both backends, because `documents.user_id` must be checked where the
  documents are. `factory.build_repositories()` assembles the selected set.
- Input validation (`prepare.py`) and row mapping (`rows.py`) are shared by both backends.
- Driver (approved dependency): `psycopg[binary]` 3.x, no connection pool yet (one connection per unit of work).
  Imported lazily, only in `pg_connection.py`; the storage import guard allows `psycopg` in `pg_*.py` only.
- Schema (`ensure_postgres_tables()`, PostgreSQL 14+, one transaction under an advisory lock, run once per process):
  `tenant_id NOT NULL` on every table; child rows reference `(tenant_id, id)`; ids stay globally unique; `users` is
  keyed by `(tenant_id, id)`; `seq` identity columns replace `rowid`; ordered and compared columns are
  `COLLATE "C"`; timestamps and JSON stay `TEXT`; page text is `BYTEA` (UTF-8) because `TEXT` cannot hold NUL.
- `review_events` is append-only: triggers reject `UPDATE`, `DELETE` and `TRUNCATE`.
- Concurrency: `READ COMMITTED` set explicitly; each job transition and each id-conflict check is one conditional
  statement; writers that need a live document lock its row.

## What stays on SQLite in PostgreSQL mode
`conversations`, `messages`, `company_profile`, `alert_recipients` and `alert_log` have no repository and no tenant
column yet. The SQLite file is therefore still required, and must be shared by every process that uses them.
In PostgreSQL mode users exist only in PostgreSQL, so `conversations.user_id` points at no row of the SQLite `users`
table. This works because the legacy connection does not enforce foreign keys; it ends with a conversation repository.

## Alert dispatch (Principle 5)
- The alerts service and the CLI (`python -m app.alerts.run`) read deadlines through `repos.deadlines.list_active`
  in both modes. `check_dispatch_readiness` / `dispatch_alerts` without `deadlines=` still read the legacy SQLite
  table, and raise in PostgreSQL mode instead of reporting "nothing to send".
- Recipients and the alert log are installation-wide, so only the default tenant is dispatched; any other tenant gets
  `DispatchBlocked`. This includes `readiness`; `GET /v1/alerts/*` already answers 403 for another tenant before
  reaching it.
- **Behaviour change in SQLite mode too:** the CLI used to scan every active row of `deadlines`, whatever its tenant.
  It now sends the default tenant's deadlines only (approved 2026-12-03). Deadlines of other tenants are not alerted
  until recipients and the alert log become per-tenant. The CLI logs `deadlines_skipped_other_tenants count=N` when
  active ones are skipped, through `DeadlineRepository.count_active_other_tenants`: the one deliberate cross-tenant
  answer, a number with no row, id or tenant name.

## Consequences and limits
- Selecting PostgreSQL copies nothing by itself: documents, results, audit events, deadlines and jobs already in SQLite
  are not read, so their alerts stop. Before switching an existing install, run the migration of ADR 0005.
- `TEXT` columns other than page text reject NUL in PostgreSQL (`psycopg.DataError`); SQLite accepts it.
- SQLite users are not tenant-scoped (legacy table); PostgreSQL users are.
- `deadlines.created_at` is `YYYY-MM-DD HH:MM:SS` in SQLite (legacy default) and UTC ISO-8601 with an offset in
  PostgreSQL. Nothing parses it.
- `app/alerts/run.py` is an entry point and imports `app.services`.
- Chroma is unchanged: collections still do not carry the tenant, and the Celery worker stays at concurrency 1.
- Follow-ups: connection pool, repositories for the remaining tables, tenant-aware Chroma (data migration: ADR 0005).

## Verification
- Offline (part of `python check_health.py`): the contract suite `tests/storage_contract/` on SQLite; DDL checks
  (`tests/test_storage_pg_schema.py`); connection, validation and statement-shape tests with doubles
  (`tests/test_storage_pg_wiring.py`). These do **not** prove PostgreSQL behaviour.
- Real server (opt-in): set `TEST_DATABASE_URL` and the same contract suite also runs on PostgreSQL, one throw-away
  schema per test. It refuses a URL that points at the database of `DATABASE_URL`.

```
docker run --rm -d --name doc-pg-test -e POSTGRES_PASSWORD=contract -e POSTGRES_DB=contract -p 127.0.0.1:55432:5432 postgres:16
set TEST_DATABASE_URL=postgresql://postgres:contract@127.0.0.1:55432/contract
python -m pytest tests/storage_contract -q -p no:cacheprovider
docker stop doc-pg-test
```

Executed on 2026-12-03 against a throw-away `postgres:16` container (16.16): 256 passed, 128 of them on PostgreSQL,
with no change to the backend code. It covers the repositories, a repeated and concurrent schema setup, and the
service layer from upload to removal (model and vector ports faked). Not covered: other server versions, a remote or
managed server, and load.

## Alternatives considered
- SQLAlchemy or Alembic: a second query layer and more dependencies for eight small tables; rejected.
- `timestamptz` / `JSONB`: values would no longer round-trip exactly as stored; rejected.
- Reading deadlines from both stores in the dispatcher: two sources of truth; rejected.
- An embedded PostgreSQL for the offline suite: another dependency with binaries; rejected.

## Addendum (2026-12-03): connection pool
The "no connection pool yet" decision and follow-up are closed by ADR 0006: long-running processes open a pool; the
command line tools and the tests keep one connection per unit of work.

## Addendum (2026-12-04): nothing stays on SQLite
"What stays on SQLite in PostgreSQL mode" and the default-tenant dispatch rules are superseded by ADR 0007: the five
tables have PostgreSQL repositories, PostgreSQL mode writes no SQLite file, and every tenant is dispatched to its own
recipients. The dispatcher no longer has a legacy default source at all.

## Addendum (2026-12-04): vectors
"Chroma is unchanged" is superseded by ADR 0008: PostgreSQL mode keeps tenant-scoped vectors in `pgvector`, and the
server needs that extension. For the contract suite use the image `pgvector/pgvector:pg16` (command in ADR 0008) in place
of the `postgres:16` command above.
