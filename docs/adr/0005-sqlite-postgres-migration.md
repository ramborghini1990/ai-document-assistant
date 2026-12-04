# ADR 0005: SQLite to PostgreSQL data migration

- Date: 2026-12-03
- Status: accepted

## Context
ADR 0004 added the PostgreSQL repositories but copied no data: switching an existing install started with empty
repositories, and its deadline alerts stopped. The repository write methods cannot do the copy, because they make new
ids and timestamps (`record_edits`, `save_result`, `jobs.create`). The SQLite `users` table has no tenant column.

## Decision
`python -m app.storage.migrate [--dry-run]` is a one-time, add-only cut-over from `ASSISTANT_DB_PATH` to
`DATABASE_URL`.

- **Scope:** `users`, `documents`, `document_pages`, `extraction_results`, `extraction_records`, `review_events`,
  `deadlines`, `jobs`, in that order, every tenant. Each row keeps its id, `tenant_id`, JSON text and timestamps. Rows
  are inserted in SQLite `rowid` order, so the `seq` identity keeps the order of equal timestamps. The only
  conversions are page text (`TEXT` to UTF-8 `BYTEA`) and `deadlines.active` (`0` / `1` to boolean).
- **Add-only, all or nothing:** a missing row is inserted, an identical one is skipped, a differing one is a conflict.
  Nothing is updated or deleted. One target transaction, under an advisory lock, holds every insert and reads every
  source row back before it commits. The pages of a document and the records of a result are compared as whole sets.
- **Never guess:** the run is blocked, and nothing is copied, by: a missing or blank tenant on any row that has the
  column; a child of another tenant than its parent; an orphan; a document without its user; a deadline whose
  `source_document_id` names a document of another tenant; a wrong storage type, an out-of-range integer or NUL outside
  page text; JSON or a status that the strict readers reject. A `NULL` `source_document_id` stays `NULL`, and one that
  names no document is copied as stored (legacy rows; neither database has a foreign key there). A non-ISO `due_date`
  is copied unchanged and reported.
- **Users:** one target row per tenant of the user's documents and jobs. A user with neither goes to
  `DEFAULT_TENANT_ID` (ADR-012) and is counted separately. An existing target user with another `created_at` is a
  warning: the id is the whole identity.
- **Jobs:** `queued` and `running` rows are copied unchanged, with a warning; the existing expiry and stale rules end
  them.
- **Source:** opened with `mode=ro` and read in one transaction. A missing file, table or column is an error.
- **Output:** counts, tenant ids, tables, row keys (ids and key columns) and column names; no other stored value, never
  the URL or a driver message
  (`LOG_LEVEL=DEBUG` shows the details of an unexpected failure, which may quote stored data). Exit code 0 success,
  1 blocked or rolled back, 2 not started.
- **Layout:** pure rules in `migration_plan.py`, source in `sqlite_migration.py`, target in `pg_migrate.py`, entry point
  `migrate.py`, which alone in `app/storage` imports `app.logging_config`.

## Cut-over procedure
1. Stop the application, the API, the workers and the scheduled alerts CLI.
2. Back up the SQLite file and the target database.
3. With `DATABASE_URL` unset, bring the SQLite schema up to date and stamp rows of the legacy writers:
   `python -c "from app.services.bootstrap import ensure_schema; ensure_schema()"`.
4. Set `DATABASE_URL`, run `python -m app.storage.migrate --dry-run` and fix what it reports.
5. Run `python -m app.storage.migrate`.
6. Run the dry run again: every table must show `to_insert=0`.
7. Start the processes with `DATABASE_URL` set. Keep the SQLite file as a backup (ADR 0007).

`.env` is loaded by `app.config`, so a `DATABASE_URL` written there also applies to step 3: comment it out until step 4.

## Consequences
- An existing install can move to PostgreSQL and keep its audit trail. Deadline ids are unchanged, so the SQLite
  `alert_log` still matches and a sent alert is not sent again.
- Running it again later is safe but is not a synchronisation: a row changed on either side after the first run (a
  removal, a re-extraction, a deadline or job transition) is a conflict, and then new rows are not copied either.
- All rows are held in memory and sent in one transaction. This suits a single-company install; it has not been
  measured with a large archive.
- A run that stops at a conflict or rolls back may leave the empty tables it created.
- Chroma is not touched: `document_id` is unchanged, so the chunks still belong to their documents.
- Invariants: values and field statuses are copied, never recomputed (Principle 1); `review_events` is only inserted
  into and its triggers stay on; the source is never written; no new dependency.

## Verification
- Offline (part of `python check_health.py`): `tests/test_storage_migrat*.py`, `tests/test_storage_pg_migrate.py`.
  These use a target double and do **not** prove PostgreSQL behaviour.
- Real server (opt-in): `tests/storage_contract/test_live_migration.py`, collected only with `TEST_DATABASE_URL`
  (container commands in ADR 0004). Executed on 2026-12-03 against `postgres:16` (16.16): the whole contract suite,
  270 passed, 14 of them migration tests. The deadline link check was added afterwards; it is part of the source checks
  and is covered offline only. Not covered: other server versions, a remote server, volume, and a real
  user database.

## Alternatives considered
- Writing through the repositories: new ids and timestamps, so the audit trail would be rewritten.
- Upsert or two-way synchronisation: needs rules for which side wins, and updates to an append-only trail.
- Skipping invalid rows and copying the rest: a partial archive that looks complete.
- A generic table-copy statement built from names: weakens the guard against interpolated SQL.
- A general migration library: a new dependency for one cut-over.

## Addendum (2026-12-04): five more tables
ADR 0007 adds `company_profile`, `conversations`, `messages`, `alert_recipients` and `alert_log` to the scope, with
their blockers. Message content is converted to `BYTEA` like page text, and `alert_recipients.active` to boolean.
Step 7 of the procedure changes: nothing is left to read from the SQLite file; keep it as a backup.

## Addendum (2026-12-04): vectors are not migrated
Since ADR 0008 the target needs `pgvector`, and PostgreSQL mode no longer reads Chroma: migrated documents have no
vectors and a question about them is refused. "`document_id` is unchanged, so the chunks still belong to their documents"
no longer holds. Re-indexing from `document_pages` is the agreed follow-up, to be done before a real cut-over.

## Addendum (2026-12-04): row-level security
The migration runs as the restricted role of ADR 0010. It binds each insert to the tenant of its row and reads the
target once for every tenant of the source. A row of a tenant that the source does not have is not visible: if it holds
a source id or key, the dry run does not report it and the migration rolls back at the insert.
