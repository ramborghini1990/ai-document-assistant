# app/storage — local rules

Loaded when Claude reads or edits files in this folder.

- Repositories are the only place SQL for documents, pages, extraction results, review events, deadlines,
  background jobs, users, company profiles, conversations, messages, alert recipients, the alert delivery outbox, the
  alert log and the monthly KPI snapshots lives. Protocols are in `protocols.py`; implementations are `sqlite_*.py` and `pg_*.py`
  (ADR 0004); `factory.build_repositories()` picks the set from `DATABASE_URL`.
- Two backends, one behaviour: validate in `prepare.py`, map rows in `rows.py` (never a private copy), and add every
  behaviour to `tests/storage_contract/`. A new Protocol method needs a row in `CALLS` there.
- Imports: stdlib, `app.config`, `app.domain` and `app.storage` only (a test enforces it), plus `psycopg` in `pg_*.py`
  only, imported inside a function in `pg_connection.py`, and `cryptography` in `backup_crypto.py` only (ADR 0022). Never `streamlit`, `fastapi`, a model SDK, `app.extraction`, `app.alerts` or `app.ui`. No schema, module or field name in a string
  literal: they are opaque values here, and validating them against the registry is the service's job.
- Every public method takes keyword-only `tenant_id: Optional[str] = None` (ADR-012). `None` resolves to the
  configured default tenant; a blank value raises. A row of another tenant is "not found" and is never
  overwritten (`NotFound`, `DocumentIdConflict`, `DeadlineIdConflict`). A test checks this on every method. There are
  two cross-tenant answers and no more: the number returned by `DeadlineRepository.count_active_other_tenants`, and the
  tenant ids of `TenantDirectory` (`*_tenants.py`, outside `Repositories`, for the scheduled alert run only, ADR 0012).
  Never add one that returns rows, other ids or anything else about a tenant.
- Identity is `document_id`. `filename` / `source_document` are display names and never a lookup key. An empty
  id scope means "nothing", never "everything".
- Row-level security (ADR 0010): every `pg_*.py` method works inside `pg_connection.tenant_session(self._connect,
  tenant)`, never a bare `self._connect()`; the `tenant_id = %s` filters stay. A new PostgreSQL table goes into
  `pg_schema._PROTECTED`. `allow_cross_tenant_count` has two callers, `count_active_other_tenants` and
  `PostgresTenantDirectory`; never add another.
  Raw cross-tenant SQL (`pg_migrate.py`) binds the tenant it reads or writes. Add every new method to the binding table
  in `tests/test_storage_pg_wiring.py`; server behaviour belongs in `tests/storage_contract/test_live_rls.py`.
- Vector chunks (ADR 0008): `pg_vectors.py` is PostgreSQL only (SQLite installs use Chroma) and outside `Repositories`.
  It never calls a model; vectors arrive ready made. Same rules as a repository: `tenant_id` on every method, validation
  first, `embedding_model` separates collections. `document_chunks` is deliberately absent from `schema.py` and from the
  migration. Its tests: `tests/test_storage_pg_vectors.py`, `tests/storage_contract/test_*vector*.py`.
  Hybrid retrieval (ADR 0017): `scan_text` (a keyset page of `ChunkText`, ordered by `(document_id, chunk_index)`, never
  the vector) and `fetch_matches` (given keys, with their real cosine distance) feed the lexical side. They return text
  and never score it: BM25 and fusion are `app/rag/hybrid.py`, which this layer may not import. Both are in the
  tenant-binding table and the `CALLS` table of `tests/test_storage_pg_vectors.py`; the live ones in `tests/storage_contract/test_live_pgvector.py`
  and `test_live_rls.py`. No schema change: a stored token column or `tsvector` waits for a measured latency.
- Pool (ADR 0006): only `pg_connection.py` imports `psycopg_pool`. `open_pool()` is called by long-running processes
  through `app.services.bootstrap`, never by a repository, a CLI or import-time code; a pool that cannot serve raises and
  never falls back to a direct connection. A repository method uses one `connect()` at a time (a live test runs every
  method on a pool of one). `raw_connection()` stays direct.
- Concurrency (ADR 0011): a method that checks a row and then writes locks it first, `require_live` (`FOR UPDATE`) in
  PostgreSQL, `write_connection()` (`BEGIN IMMEDIATE`) in SQLite; several documents are locked in id order. A write built
  on an earlier read takes that read as `expected` and raises `ResultConflict`. Lock order: documents, then their
  deadlines or chunks. Real-thread tests: `tests/storage_contract/test_live_concurrency.py`.
- SQL: scoped connections only: `connection.py` (SQLite; `get_db_path()` per call, foreign keys on) or
  `pg_connection.py` (`DATABASE_URL` per call), both commit / rollback / close (or return to the pool); `?` / `%s`
  parameters for every value, UUID ids, ISO dates, UTC ISO timestamps with an offset from an injectable `Clock`. Validate all input before opening the transaction.
- Store and return, never compute: no recalculation, no status change, no repair. Reads are strict (`from_dict`)
  and raise `ValueError` naming the row and key. `review_events` is append-only (triggers); do not add an update
  or delete method for it.
- Data migration (ADR 0005: `migrate.py`, `migration_plan.py`, `sqlite_migration.py`, `pg_migrate.py`) is the one raw,
  cross-tenant copy outside the repositories. It is add-only, all or nothing, reads the source read-only and copies
  stored text verbatim; its output contains no stored value other than ids, tenant ids and key columns. A new table or column goes into `TABLES`, both select
  lists and the insert statement (a test compares them with `pg_schema.py`). `migrate.py` is the only module here that
  may import `app.logging_config`.
- `alert_outbox` (ADR 0012): one row per alert and recipient. `claim` is one conditional `UPDATE` per key, keys in the
  order of `prepare.alert_keys`; `finish` writes the state and the `alert_log` entry in one transaction. A `sending` or
  `unknown` row is never claimed again, and `unknown` is only set by a later claim that finds the old one expired. The
  PostgreSQL statements are written out literally (a test allows only column lists to be interpolated).
- `jobs` (ADR 0003): every state change is one conditional `UPDATE` that returns `False` when it does not apply
  (wrong status, unknown id, another tenant), and a terminal job never changes. Kinds and codes are opaque strings here;
  only the status is checked (`app.domain.jobs.JobStatus`). Params and results are JSON objects, never bytes.
- New table or column: additive only, in both `schema.py` (`ensure_storage_tables`) and `pg_schema.py`
  (`CREATE TABLE IF NOT EXISTS` does not add a column to an existing table), with tests in
  `tests/test_storage_schema.py` and `tests/test_storage_pg_schema.py`. Tests use the `isolated_database` fixture, never `assistant.db`.
- Approved exceptions to "additive only" (SQLite) rename an old table to `<name>_legacy` and copy it into the current
  one in one transaction: `document_pages` (`schema.py`, `tests/test_storage_legacy_pages.py`), `company_profile` and
  `alert_recipients` (`schema_upgrades.py`, `tests/test_storage_global_upgrade.py`, ADR 0007). A legacy table has no
  `tenant_id` and is never read by a repository. Rows of removed documents are deleted from `document_pages_legacy`,
  during the upgrade and by `mark_removed` (ADR 0001, addendum 2026-12-03). Another rebuild needs the user's go.
- Backup and restore (ADR 0019: `backup.py`, `pg_backup.py`, `backup_cli.py`) is the second raw, whole-instance tool next to the
  migration. It never opens a repository and returns no stored value: its manifest holds checksums, versions and the kind of
  store, never a tenant id, a count, a URL or a password. SQLite is copied from a read-only connection with SQLite's backup API; Chroma's
  folder is read in place and the backup is refused if it changed meanwhile. PostgreSQL goes through `pg_dump`, `pg_restore` and `psql`
  as the **administrator** of `BACKUP_DATABASE_URL`, never as the application role (the policies would hide rows: a partial dump that looks
  complete), with the password in `PG*` variables only. A restore verifies the archive before it touches anything, moves a target aside
  instead of deleting it, and ends with `pg_backup.verify_row_security` (every `PROTECTED_TABLES` entry enabled and forced, both policies,
  no owner that bypasses them). `pg_restore` messages can quote rows: DEBUG only. `backup_cli.py` is the second module here that may import
  `app.logging_config`. There is no per-tenant backup or restore and no API endpoint for either (a permission would be new: ask first).
  Tests: `tests/test_backup_*.py` (offline) and `tests/storage_contract/test_live_backup_restore.py` (`TEST_DATABASE_URL`).
- Encrypted, scheduled, pruned backups (ADR 0022: `backup_crypto.py`, `backup_retention.py`, `backup_run.py`, `backup_offsite.py`). The archive
  of ADR 0019 is unchanged; with a key it is streamed into an authenticated AES-256-GCM container (`backup_crypto.py`: chunks, a key per archive by
  HKDF, a last-chunk flag, the header as associated data). Encrypted is decided by the magic bytes, never the name. Reading authenticates the whole
  file into a scratch file before anything is parsed; with a key configured a plain archive is refused unless `allow_unencrypted`. The key is an
  argument (`app.config.get_backup_encryption_key`: `BACKUP_ENCRYPTION_KEY` or `_FILE`, at least 32 bytes, not `ERASURE_KEY`); it is never in
  `.env`, an archive, the database, a log line or a message (the CLI refuses to start if `.env` holds it or an `RCLONE_*` / AWS credential).
  `backup_retention.py` deletes only archives it verified in full, keeps the newest valid one and never counts or deletes an unverified one;
  age and order come from the stamp in the name and an injected clock. `backup_offsite.py` runs only `rclone copyto --immutable`, `lsjson` and
  `version`, only on encrypted archives, with the application's settings withheld from rclone's environment: never a delete, sync, purge or move
  on the remote. `backup_run.py` is the scheduler entry point (backup, verify, off-host copy, retention, `.last-success-<kind>` marker, a lock
  file). No compose scheduler and no Docker socket (decided 2026-12-11). Tests: `tests/test_backup_crypto.py`, `test_backup_encrypted_roundtrip.py`,
  `test_backup_cli_encryption.py`, `test_backup_retention.py`, `test_backup_run.py`, `test_backup_offsite.py`, `test_backup_config.py`,
  `tests/test_deploy_backup.py`; live: the last three tests of `test_live_backup_restore.py`.
- `model_usage` (ADR 0021: `sqlite_usage.py`, `pg_usage.py`, `ModelUsageRepository`): one counter per tenant, `YYYY-MM` period and kind (an
  opaque string here). `reserve` is one conditional upsert (`... WHERE used + n <= limit`) and returns `False` with nothing changed when it does
  not fit; never read, then write. `release` floors at zero and creates nothing. The limit is the caller's argument: this layer never reads
  the configuration. Tests: `tests/storage_contract/test_contract_usage.py` (includes a 20-thread race).
- Personal data (ADR 0020: `sqlite_privacy.py`, `pg_privacy.py`, `PrivacyRepository`) is the only code that reads or changes the rows of one
  person across tables: an export is `user_footprint` / `recipient_footprint`, an erasure is `erase_user` / `erase_recipient`, one
  transaction each, with an `alias_for(ledger_id)` callable that the service gives (storage never sees `ERASURE_KEY`). It never writes
  `review_events` (a test scans the SQL for any write to it or to `erasure_ledger` other than the ledger `INSERT`), refuses with
  `ErasureBlocked` while a job of the user is `queued` / `running` or a delivery is `sending`, deletes `pending` / `failed` deliveries of an
  erased recipient (they must never be sent) and returns `NotFound` for a subject another tenant owns. `erasure_ledger` is append-only
  (triggers), under row-level security, in `TABLES` of the migration, and holds aliases and counts, never the erased value. Export columns
  live in `rows.EXPORT_*_COLUMNS` (never a claim token). A new column or table must be classified in `app/domain/privacy.py` `INVENTORY`: a
  test fails until it is. Setting a job's `requested_by` to an alias is not a status change; a terminal job still never changes status.
  `mark_removed` also redacts `deadlines.description` of the removed document (`REDACTED_DESCRIPTION`). `NotFound` from `erase_user` is the
  fixed `user not found` (the subject may be an email and the API returns the message). PostgreSQL `erase_user` locks in the order documents,
  `pg_locks.lock_user` (exclusive), the `users` row `FOR UPDATE`, then the rest; `jobs.create` takes the same lock shared (a job has no
  foreign key to the user), and `documents.add` / `conversations.create` read the user `FOR KEY SHARE`. A new writer that names a user must
  do the same (the offline, add-only migration of ADR 0005 is the one exception). Live proof: `tests/storage_contract/test_live_concurrency.py`.
