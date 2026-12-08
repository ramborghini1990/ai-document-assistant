# Project State Tracking — Modular Platform Architecture (v2.7)
- **Architecture Phase:** Phase 1 of 3 (Advanced/Feature-Complete MVP — Streamlit + SQLite + Local ChromaDB), ~95% complete — see *Strategic Architecture Roadmap* below.
## Current Status
- **Current Milestone:** Phase 2 alert delivery outbox and scheduled alert run done (ADR 0012). Open: tenant in Chroma (SQLite installs), UI authentication.
- **System Architecture:** Modular Multi-Tenant Document Intelligence & Compliance Platform
- **Stability Status:** 100% Operational, Zero-Hallucination Verified, Fully Backward Compatible.
- **Test Suite Status:** 2344/2344 offline Pytest tests passing and mypy strict clean (113 files), verified via `python check_health.py`. The opt-in live contract suite passed on 2026-12-08 against `pgvector/pgvector:pg16` (978 tests on SQLite / Chroma and PostgreSQL 16, direct and pooled).
---

## Completed Milestones:

### 2026-12-08 — Phase 2: alert delivery outbox and scheduled alert run (ADR 0012)
- Storage: table `alert_outbox`, one row per alert and recipient (`pending`, `sending`, `sent`, `failed`, `unknown`), with an atomic claim and the `alert_log` entry written in the same transaction; under row-level security and in the SQLite to PostgreSQL copy (`app/storage/sqlite_outbox.py`, `pg_outbox.py`, `schema.py`, `pg_schema.py`, `app/domain/alerts.py`, `deploy/postgres/10-app-role.sh`).
- Dispatch: before this change two overlapping runs could send the same message twice, and a log failure after a successful send was recorded as failed and sent again. A run now sends only what it claimed; a claim older than `ALERT_CLAIM_TIMEOUT_SECONDS` becomes `unknown`, is logged as a warning and is never resent automatically (`app/alerts/dispatcher.py`, `app/services/alerts.py`).
- Scheduler: `python -m app.alerts.run --all-tenants`, a Celery task and a `beat` service that stays idle until `ALERT_DISPATCH_TIME` (HH:MM, UTC) is set. The tenant list is a read-only lookup that returns ids of tenants with active deadlines and nothing else (`app/storage/pg_tenants.py`, `sqlite_tenants.py`, `worker/celery_app.py`, `worker/tasks.py`, `docker-compose.yml`). `.env.example` is to be updated by hand.
- Verification: live contract suite 978 passed on `pgvector/pgvector:pg16`, then `test_live_concurrency.py` 13 passed after one test was tightened; two of the four outbox race tests fail on a deliberately broken claim, the other two do not. `beat` was started in a container without network; the Compose stack was not started and no real message was sent. Invariant review: pass.
- Limits: delivery is not exactly once (no provider idempotency key); an `unknown` delivery needs a person and has no requeue command; every process that can send must be restarted together on upgrade.
- Suite: 2344 passed (was 2232); mypy strict clean on 113 source files (`python check_health.py`). New tests: `tests/storage_contract/test_contract_outbox.py`, `test_contract_tenants.py`, `tests/services/test_service_alert_outbox.py`, `test_service_alert_scheduler.py`, `tests/worker/test_worker_alerts.py`.

### 2026-12-08 — Phase 2: concurrency and multi-worker safety (ADR 0011)
- Storage: a result is replaced only if it still holds what the caller read, with its audit events in the same transaction (`replace_results`), and a deadline sync checks the same for the documents it read (`sync_documents`); `app/storage/pg_extractions.py`, `sqlite_extractions.py`, `pg_deadlines.py`, `sqlite_deadlines.py`. Removing a document deactivates its deadlines in the removal transaction (`pg_documents.py`, `sqlite_documents.py`). No schema change.
- Services: before this change a second reviewer could revert the first, and a re-extraction could overwrite a review without an audit event. A stale save or sync now raises `StaleGrid` (API 409); extraction retries and then reports the document as failed (`app/services/review.py`, `extraction.py`, `deadlines.py`; `app/ui/streamlit_app.py`).
- Worker: `CELERY_WORKER_CONCURRENCY` (default 2 with `DATABASE_URL`, 1 without); a worker without PostgreSQL refuses more than one job, including `-c` and `--autoscale`; the schema is prepared once in the parent process (`app/config.py`, `app/services/worker_settings.py`, `worker/celery_app.py`, `worker/tasks.py`, `docker-compose.yml`). `.env.example` is to be updated by hand.
- Verification: live contract suite 834 passed on `pgvector/pgvector:pg16`; a Linux prefork worker with 2 processes ran 12 jobs that make no model call. Invariant review: pass after fixes.
- Limits: alerts can still be sent twice by two dispatch runs (next step); two jobs on the same document can both call the model; the Streamlit grid does not hold the version it drew; clearing the registry during a sync or removal can deadlock on PostgreSQL; several worker containers and more than 2 jobs under load were not tested.
- Suite: 2232 passed (was 2181); mypy strict clean on 108 source files (`python check_health.py`). New tests: `tests/services/test_service_concurrency.py`, `tests/storage_contract/test_contract_atomic_writes.py`, `tests/storage_contract/test_live_concurrency.py`, `tests/worker/test_worker_concurrency.py`.

### 2026-12-04 — Phase 2: PostgreSQL row-level security per tenant (ADR 0010)
- Storage: row-level security enabled and forced on all 14 tables, policy bound to the transaction-local `app.tenant_id` (`app/storage/pg_schema.py`); repositories and the chunk store bind it with `tenant_session()` (`app/storage/pg_connection.py`). The schema setup refuses a superuser or `BYPASSRLS` role. A second setting allows `count_active_other_tenants` to read active deadlines of other tenants.
- Migration: `app/storage/pg_migrate.py` and `app/storage/migration_plan.py` bind the tenant of each row and compare per source tenant. A dry run does not see rows of a tenant that exists only in the target.
- Deployment: `deploy/postgres/10-app-role.sh` creates the restricted application role; `docker-compose.yml` no longer passes the administrator password to the application containers. Breaking: an install that connects as a superuser does not start; an existing volume needs the role script (`README.md`). `.env.example` is to be updated by hand (`POSTGRES_APP_PASSWORD`, optional `POSTGRES_APP_USER`).
- Verification: live contract suite 771 passed on `pgvector/pgvector:pg16`; after the review fixes only the live migration tests were rerun (17 passed). Compose smoke test on a fresh volume and on an upgraded one; the final table list of the role script was checked separately on a scratch database. Invariant review: pass.
- Limits: the policies guard against application errors, not against arbitrary SQL run with the application credentials; `TRUNCATE` and DDL are not covered; `pg_dump` must run as the administrator.
- Suite: 2181 passed (was 2042); mypy strict clean on 107 source files (`python check_health.py`). New tests: `tests/test_storage_pg_rls.py`, `tests/storage_contract/test_live_rls.py`.

### 2026-12-04 — Phase 2: API authentication and role-based access (ADR 0009)
- Verification: `app/auth/verifier.py` (RS / ES signatures; key from `AUTH_PUBLIC_KEY_FILE` or `AUTH_JWKS_URL`); roles `admin`, `rsga`, `auditor`, `viewer` and claim mapping in `app/domain/auth.py`; `app/services/auth.py`; `AUTH_*` settings in `app/config.py`. New pinned dependencies: `PyJWT[crypto]`, `cryptography`.
- API: `api/deps.py` takes tenant, user and reviewer from the token; every `/v1` route declares a permission; answers 401 / 403 / 503. Identity headers are accepted only with `AUTH_MODE=headers`, which is refused when `DATABASE_URL` is set.
- Breaking: the API does not start without `AUTH_*` settings or `AUTH_MODE=headers`; the Docker Compose stack needs token settings in `.env`. `.env.example` is to be updated by hand.
- Not covered: UI and CLI authentication, PostgreSQL Row-Level Security.
- Not verified: a real identity provider, a running server in `jwt` mode, a compose stack run, the live PostgreSQL contract leg (not rerun).
- Suite: 2042 passed (was 1830); mypy strict clean on 107 source files (`python check_health.py`). New tests: `tests/test_domain_auth.py`, `tests/test_auth_verifier.py`, `tests/services/test_service_auth.py`, `tests/api/test_api_auth.py`, `tests/api/test_api_permissions.py`.

### 2026-12-04 — Phase 2: local cut-over and re-indexing items closed
- Decision: the rows in the local `assistant.db` (old test documents, `extracted_records`, `document_meta`) are demo and test data from company presentations. They are not migrated to PostgreSQL or re-indexed; a fresh PostgreSQL deployment starts clean.
- Closed without implementation: re-indexing from `document_pages`, the trial of the SQLite upgrade on a copy of the local database, the decision on the two legacy tables (not copied) and the local cut-over. Recorded in the addendum of `docs/adr/0008-pgvector-index.md`.
- Unchanged: `python -m app.storage.migrate` stays available; there is no re-indexing command, so a document without vectors for the configured embedding model must be uploaded again. The ADR 0007 upgrade and a real (not dry-run) migration have not been run on a user database.
- Next: authentication / RBAC, and tenant-aware Row-Level Security / concurrency. Still open: tenant in Chroma (SQLite installs). `CLAUDE.md` §1 updated.
- Documentation only. Suite: 1830 passed (unchanged); mypy strict clean on 103 source files (`python check_health.py`).

### 2026-12-04 — Phase 2: tenant-scoped vector index in PostgreSQL with `pgvector` (ADR 0008)
- Storage: table `document_chunks` in `app/storage/pg_schema.py` (composite key to `documents`), `PostgresChunkStore` in `app/storage/pg_vectors.py` (exact cosine search, per tenant and embedding model); `mark_removed` in `app/storage/pg_documents.py` deletes the chunks.
- Services: `VectorIndex` in `app/services/ports.py` takes `tenant_id`; `PgVectorIndex` in `app/services/adapters.py`; `app/services/bootstrap.py` selects it when `DATABASE_URL` is set. Chroma stays the default and does not store the tenant.
- Behaviour in PostgreSQL mode: a question that includes a document without vectors is refused. Documents migrated from SQLite or indexed in Chroma have none until the re-indexing follow-up exists; they must be uploaded again.
- Stack: `docker-compose.yml` uses `pgvector/pgvector:pg16` and has no `chroma` service. Reusing a `postgres:16` volume logs a collation version mismatch (older Debian in the new image); the repair is in `README.md`.
- Verified live: contract suite 657 passed; compose smoke test with five healthy services, ingestion and an answer with a real model key, another tenant refused, vectors kept across a restart and deleted with the document (run before the two review fixes: the dimension-check lock and `is_chroma_server_set`). Not verified: the collation repair on a real stack, a managed PostgreSQL server.
- Suite: 1830 passed (was 1736); mypy strict clean on 103 source files. New tests: `tests/test_storage_pg_vectors.py`, `tests/services/test_service_pgvector_adapter.py`, `tests/storage_contract/test_contract_vectors.py`, `tests/storage_contract/test_live_pgvector.py`.

### 2026-12-04 — Phase 2: tenant-scoped profile, conversations, alert recipients and alert log (ADR 0007)
- Storage: `ProfileRepository`, `ConversationRepository`, `RecipientRepository`, `AlertLogRepository` in `app/storage/` (`sqlite_*.py`, `pg_*.py`); `app/storage/schema_upgrades.py` upgrades older SQLite layouts on start, keeping `company_profile_legacy` and `alert_recipients_legacy`; `app.storage.migrate` copies the five tables.
- Services and API: `app/services/{profile,chat,alerts}.py` use the context's tenant; `require_default_tenant` / `DefaultTenantOnly` removed from `api/deps.py`; the dispatcher in `app/alerts/dispatcher.py` takes deadlines, recipients and ledger as required arguments.
- Operation: `python -m app.alerts.run` gained `--tenant` (default `DEFAULT_TENANT_ID`); in PostgreSQL mode `app/services/bootstrap.py` writes no SQLite file.
- Behaviour changes: question and answer are saved together; any tenant can manage its recipients and send through the installation's SMTP / Twilio accounts, and the tenant header is still unauthenticated.
- Not verified: the upgrade and the migration on a real user database (back up the SQLite file before the first start); a real SMTP / Twilio send; a compose stack run.
- Suite: 1736 passed (was 1522); mypy strict clean on 102 source files; live contract suite on `postgres:16`: 626 passed.

### 2026-12-03 — Phase 2: PostgreSQL connection pool, Chroma server option and Docker Compose stack (ADR 0006)
- Pool: `app/storage/pg_connection.py` adds `open_pool()` / `close_pool()` on `psycopg-pool==3.3.3`, opened through `app/services/bootstrap.py` by `api/main.py`, `worker/tasks.py` and `app/ui/streamlit_app.py`; settings `DB_POOL_MIN_SIZE`, `DB_POOL_MAX_SIZE`, `DB_POOL_TIMEOUT_SECONDS` in `app/config.py`. CLIs and tests keep one direct connection per unit of work.
- Vector store: `CHROMA_SERVER_URL` selects a Chroma server in `app/rag/vectorstore.py`; unset keeps the local persistent client.
- Containers: `Dockerfile`, `.dockerignore` and `docker-compose.yml` (UI, API, worker, `postgres:16`, `redis:7`, `chromadb/chroma:1.5.9`; healthchecks, named volumes, localhost ports); documented in `README.md`.
- Fix: `worker/celery_app.py` now names the task module; before, `celery -A worker.celery_app worker` registered no task.
- Verified live: contract and pool tests on `postgres:16` (16.16), 399 passed; compose smoke test with six healthy services, one job through Redis, vectors shared between containers and data kept across a restart. Not run: a successful ingestion or chat answer with a real model key, and moving an existing install into the stack.
- Suite: 1522 passed (was 1443); mypy strict clean on 95 source files. New tests: `tests/test_storage_pg_pool.py`, `tests/test_vectorstore_server.py`, `tests/test_deploy_files.py`, `tests/api/test_api_lifespan.py`, `tests/worker/test_worker_pool.py`, `tests/storage_contract/test_live_pool.py`.

### 2026-12-03 — Phase 2: upgrade of the legacy SQLite `document_pages` table
- `app/storage/schema.py`: `ensure_storage_tables()` renames a pre-repository `document_pages` table to `document_pages_legacy` and copies its pages into the current table in one transaction (tenant from the document, `is_scanned` kept in `extra_json`); an unknown layout or a row that cannot be copied as stored refuses the upgrade.
- Removal: pages of removed documents are not copied and are deleted from the legacy table; `app/storage/sqlite_documents.py` `mark_removed` deletes the document's legacy rows too. Decision and limits in the ADR 0001 addendum; rule in `app/storage/CLAUDE.md`.
- `.gitignore`: `*.db-wal`, `*.db-shm`, `*.db.backup`.
- Local install: 48 pages upgraded; one missing `users` row backfilled by hand; `python -m app.storage.migrate --dry-run` against `postgres:16` (16.16) then passed (104 users, 86 documents, 48 pages, 21 deadlines, tenant `default`). The cut-over itself has not been run.
- Open: the migration does not copy the legacy tables `extracted_records` and `document_meta`, which no current code reads.
- Tests: `tests/test_storage_legacy_pages.py`. Suite: 1443 passed (was 1412); mypy strict clean on 95 source files.

### 2026-12-03 — Phase 2: SQLite to PostgreSQL data migration (`python -m app.storage.migrate`, ADR 0005)
- Tool: `app/storage/migrate.py` (CLI, `--dry-run`), `migration_plan.py` (source checks and row classification), `sqlite_migration.py` (read-only snapshot), `pg_migrate.py` (inserts); `MigrationError` / `MigrationRolledBack` in `errors.py`.
- Semantics: eight repository tables copied with their ids, tenants, JSON text and timestamps; add-only and all or nothing (insert missing, skip identical, any invalid source row or differing target row copies nothing; a deadline linked to another tenant's document is invalid, a missing document is not); every source row is read back before the commit.
- Users: one row per tenant of the user's documents and jobs; a user with neither goes to `DEFAULT_TENANT_ID` and is counted separately.
- Not copied: conversations, messages, company profile, alert recipients, alert log (SQLite, ADR 0004) and Chroma. Deadline ids are unchanged, so sent alerts are not sent again.
- Tests: `tests/test_storage_migrat*.py`, `tests/test_storage_pg_migrate.py`, `tests/storage_contract/test_live_migration.py` (collected only with `TEST_DATABASE_URL`); the live suite passed on `postgres:16` (16.16), 270 tests. Not yet run on a real user database.
- Suite: 1412 passed (was 1272); mypy strict clean on 95 source files.

### 2026-12-03 — Phase 2: PostgreSQL storage backend (`DATABASE_URL`, ADR 0004)
- Storage: `app/storage/pg_*.py` implement the five repository Protocols and the new `UserDirectory` (`sqlite_users.py` for SQLite); validators and row mappers are shared (`prepare.py`, `rows.py`); `factory.build_repositories()` selects the backend; `psycopg[binary]==3.3.9` pinned.
- Alerts: `app/services/alerts.py` and `python -m app.alerts.run` read deadlines through `repos.deadlines.list_active`, for the default tenant only (in SQLite mode too: other tenants' deadlines are no longer dispatched).
- Composition: `app/services/bootstrap.py` ensures the schema of the selected backend; conversations, messages, company profile, alert recipients and alert log stay on SQLite.
- Tests: `tests/storage_contract/` (SQLite always, PostgreSQL with `TEST_DATABASE_URL`), `tests/test_storage_pg_{schema,wiring}.py`, `tests/test_storage_shared.py`, `tests/test_domain_layering.py`, `tests/services/test_service_backend.py`.
- Verified live: `tests/storage_contract/` against a throw-away `postgres:16` container (16.16): 256 passed, 128 of them on PostgreSQL, with no change to the backend code.
- Open: no SQLite → PostgreSQL data migration; no connection pool; only PostgreSQL 16 has been tried.
- Suite: 1272 passed (was 1001); mypy strict clean on 91 source files.

### 2026-12-02 — Phase 2: background jobs (`worker/`) and async job endpoints
- Storage and domain: `app/domain/jobs.py` (`JobStatus` queued/running/succeeded/failed, `JobKind`), a tenant-scoped `jobs` table (`app/storage/schema.py`) and `JobRepository` / `app/storage/sqlite_jobs.py`. Every state change is one conditional `UPDATE` (compare-and-set); a terminal job never changes; status, result and error survive a restart. `FieldStatus` is untouched.
- Services: `app/services/jobs.py` (`submit_ingestion`, `submit_manual_extraction`, `submit_pipeline_extraction`, `run_job`, `get_job`, `list_jobs`; a stale running job becomes `worker_lost`, an old queued one `expired`), `job_queues.py` (`sync` and `thread` backends), `staging.py` (uploads wait in a tenant-scoped directory), the `JobQueue` / `UploadStaging` ports, `JobsUnavailable`, optional `ServiceContext` fields, and `JOB_BACKEND`, `JOB_STAGING_DIR`, `JOB_STALE_SECONDS`, `JOB_QUEUE_TTL_SECONDS` in `app/config.py` / `app/services/bootstrap.py`. The existing services are called unchanged.
- API: `api/routers/jobs.py` with `POST /v1/jobs/ingestion`, `/v1/jobs/extraction/manual`, `/v1/jobs/extraction/pipeline` (202 + `Location`, `X-Reviewer-ID` required) and `GET /v1/jobs`, `GET /v1/jobs/{id}` (tenant-scoped, 404 for another tenant); 503 `queue_unavailable`; `api/limits.py` applies the upload size cap to both upload endpoints (`checked_upload_name`). The synchronous endpoints are unchanged.
- Worker: `worker/celery_app.py`, `queue.py`, `tasks.py` (JSON only, `acks_late`, no retry, concurrency 1), loaded by `bootstrap.py` by name only for `JOB_BACKEND=celery`; `celery==5.7.0` and `redis==8.2.0` in `requirements.txt`; `worker` added to the mypy targets; local rules and a manual smoke test in `worker/CLAUDE.md`; decisions in `docs/adr/0003-background-jobs.md`.
- Accepted limits (ADR 0003): no automatic retry (ingestion is not idempotent); a staging failure leaves a `failed` job and answers 500; the `thread` backend loses queued and running jobs on a restart; one writing worker only (Chroma); API and workers must share `JOB_STAGING_DIR`; a real Redis round trip is not covered by the offline suite.
- Suite: 1001 passed (was 806); mypy strict clean on 80 source files. New tests: `tests/test_domain_jobs.py`, `tests/test_storage_jobs.py`, `tests/services/test_service_{jobs,job_queues,staging}.py`, `tests/api/test_api_jobs.py`, `tests/worker/`.

### 2026-12-02 — Phase 2: tenant-aware FastAPI adapter (`api/`) over `app/services/`
- New `api/`: `main.py` (`create_app(context_factory)`, `uvicorn api.main:app`), `deps.py` (per-request `ServiceContext` from `X-Tenant-ID` / `X-Reviewer-ID`; absent tenant = default tenant, blank or malformed = 400, no reviewer default), `errors.py` (one error envelope, status table for every service error), `schemas.py` (Pydantic v2 DTOs, field status pinned to `FieldStatus`), `limits.py` (upload cap before multipart parsing) and `routers/` for health, catalog, documents, routing, extraction, review and audit events, reports, deadlines, dashboard, alerts, chat and profile. Local rules in `api/CLAUDE.md`; decisions in `docs/adr/0002-api-adapter.md`.
- Tenancy: documents, extraction, review, deadlines and KPIs are tenant-scoped; alerts, company profile, chat and report exports answer 403 `tenant_not_supported` for any tenant other than the default one until those stores get `tenant_id`. The two headers are unauthenticated claims: run on localhost or behind a trusted gateway.
- Review: `POST /v1/review/grid` returns a `version` (hash of the stored records) and `PUT /v1/review` requires it (409 `stale_grid` otherwise), so positional row ids cannot be applied to changed records; a save, a document removal and a live dispatch need `X-Reviewer-ID`.
- Additive service functions (existing behaviour unchanged): `ingestion.list_tenant_documents` / `require_live_documents`, `identity.ensure_user` / `is_default_tenant`, `review.review_rows` / `save_review_rows` / `grid_version` / `list_audit_events`, `chat.require_conversation`, `catalog.require_module`, `health.check_readiness`, `errors.StaleGrid`; `database.ensure_user` / `get_conversation_owner`.
- Dependencies pinned: `fastapi`, `python-multipart`, `uvicorn` (`requirements.txt`), `httpx` (`requirements-dev.txt`); `pyproject.toml` adds `api` to the mypy targets; `check_health.py` label; fakes moved to `tests/fakes_support.py`.
- Suite: 806 passed (was 630); mypy strict clean on 70 source files. New tests in `tests/api/` (layering, headers, errors, documents, extraction, review, reports, deadlines, chat, alerts, profile) and `tests/services/test_service_api_support.py`. Accepted limits (ADR 0002): stale-grid check is not atomic with the save, legacy connection style in two new `database.py` helpers, filename-keyed hand-added review rows, `ensure_user` on a chat read.

### 2026-12-02 — Prep Step 5: application service layer and Streamlit UI cut-over
- New `app/services/`: `ingestion`, `routing`, `extraction`, `review`, `reports`, `deadlines`, `alerts`, `chat`, `dashboard`, `profile`, `catalog`, plus `context.py` (`ServiceContext`), `ports.py`, `adapters.py` (lazy model / Chroma / legacy SQLite wrappers), `bootstrap.py`, `errors.py`, `results.py` and local rules in `app/services/CLAUDE.md`. Importing the package loads neither `google.genai`, `chromadb` nor `streamlit`.
- `app/ui/streamlit_app.py` rewritten to read widgets, call services and render. `st.session_state` keeps only the session's `document_ids`, user / conversation ids, widget choices and the last report. Documents, page text, extraction and review results and deadlines live in the repositories; `tests/test_ui_layering.py` forbids any other `app.*` import and the old state keys.
- Review and audit: `review.save_review_grid` audits changed, added (`row_added`) and deleted (`row_deleted`) rows before saving and writes nothing for an unchanged grid; new rows must name a workspace document. EDITED values discarded by re-extraction or a route change are audited first (`reextracted`, `route_changed`); a blank `reviewer_id` (session `user_id` placeholder until SSO) refuses the request before any model call.
- Behaviour changes: the company profile is loaded from the database at start; re-extracting one document keeps the edits of the others; the deadline register, KPIs and sync are tenant-scoped through `repos.deadlines`; a second upload with an existing name is skipped and reported, and a removed document is no longer re-indexed from the uploader.
- Also changed: `app/extraction/extractor.py` resolves `generate_structured_json` through a lazy wrapper; `pyproject.toml` adds `app/services` to the mypy targets (`disallow_untyped_calls = false` there); `check_health.py` label; `docs/adr/0001-phase2-service-layer.md` (decisions, inventory, accepted debt); `tests/test_document_identity_ui.py` removed after its 5 scenarios were ported to `tests/services/`.
- Suite: 630 passed (was 514); mypy strict clean on 49 source files. New tests in `tests/services/`, `tests/test_ui_layering.py`, `tests/test_ui_smoke.py`. Still global (no tenant): alert recipients and log, company profile, conversations, Chroma collections.

### 2026-12-02 — Prep Step 4: tenant-scoped storage repositories and ISO 14001 audit trail
- New `app/storage/`: Protocols in `protocols.py` (`DocumentRepository` with persisted page text, `ExtractionRepository`, `ReviewRepository`, `DeadlineRepository`) and SQLite implementations (`sqlite_documents.py`, `sqlite_extractions.py`, `sqlite_reviews.py`, `sqlite_deadlines.py`) on scoped connections (`connection.py`). `build_sqlite_repositories()` in `factory.py` assembles them. The package imports only stdlib, `app.config` and `app.domain`; `app/storage` is a strict mypy target.
- Tenancy (ADR-012): `DEFAULT_TENANT_ID` and `get_default_tenant_id()` in `app/config.py`. Every repository method takes keyword-only `tenant_id`; `None` resolves to the default, a blank value raises, and a row of another tenant behaves as missing and is never overwritten (`NotFound`, `DocumentIdConflict`, `DeadlineIdConflict` in `errors.py`).
- Schema, additive only at the time (one later exception: the legacy `document_pages` upgrade of 2026-12-03) (`ensure_storage_tables()` in `schema.py`): new tables `document_pages`, `extraction_results`, `extraction_records`, `review_events`; nullable `tenant_id` and `documents.removed_at` on the legacy `documents` and `deadlines`; rows without a tenant are stamped with the default tenant. The migration is idempotent but not atomic (documented in the module docstring). Called from `tests/conftest.py` and `check_health.py` step 2.
- Audit trail: `review_events` is append-only (UPDATE and DELETE triggers abort), stores old and new `FieldValue`, a caller-supplied non-blank `reviewer_id` and a UTC ISO-8601 timestamp from an injectable clock (`clock.py`). Document removal soft-deletes the row and hard-deletes page text and extraction records; review events are kept. `documents.uploaded_at` is written from the same clock.
- Not wired yet: the UI, pipeline and alerts CLI still use the legacy functions. Not done, recorded in `docs/adr/0001-phase2-service-layer.md`: `tenant_id` on `users`, `conversations`, `messages`, `alert_log`, `alert_recipients`, `company_profile` (the last two need a table rebuild), tenant in Chroma collections, a shared unit of work in `app/services/`.
- New tests: `tests/test_storage_tenancy.py`, `test_storage_schema.py`, `test_storage_documents.py`, `test_storage_extractions.py`, `test_storage_reviews.py`, `test_storage_deadlines.py`. Suite: 514 passed (was 335); mypy strict clean on 31 source files. Local rules in `app/storage/CLAUDE.md`.

### 2026-12-02 — Prep Step 3: per-document UUID identity (document_id)
- Each upload gets a fresh uuid4 `document_id` (`process_single_document` in `app/ui/streamlit_app.py`, `create_document(document_id=)` in `app/database/database.py`). It is stamped on chunk metadata (`app/rag/chunker.py`, `app/rag/vectorstore.py`) and on records as `source_document_id` (`app/extraction/extractor.py`, `app/extraction/pipeline.py` `doc_ids=`, `app/extraction/review.py`, `Record` in `app/domain/models.py`). `source_document` stays a display name; every new parameter is an optional keyword.
- Chroma removal and retrieval are id-scoped: `remove_document_from_chromadb(document_id=)` and `retrieve_relevant_chunks(document_ids=)` never fall back to the file name, and an empty id list returns nothing. The UI no longer deletes by name before indexing, and the index reset removes only the session's uploads instead of calling `clear_chroma_collection`.
- `deadlines.source_document_id`: additive nullable column and index, migrated in `ensure_alert_tables` (`app/alerts/store.py`). Deadline ids for records that carry an upload id use new key spaces (`rkd|`, `did|`) in `app/alerts/deadlines.py`; records without one keep their legacy ids, pinned by tests. `deactivate_deadlines_for_document(document_id=)`, `deactivate_missing_deadlines(document_ids=)` and `sync_deadlines_to_db(active_doc_ids=)` touch only the given uploads. Rows stored before this step are not backfilled.
- Review grid: a row added by hand inherits the upload id only when its name maps to exactly one id among the original records (`dataframe_to_records`); otherwise it gets none.
- `docs/adr/0001-phase2-service-layer.md` records the decision: re-uploading a file creates a new id and new deadline ids, so alert history does not carry over. It also lists the UI layering debt and the global operations kept until the `tenant_id` step (`deactivate_all_deadlines`, `deactivate_all_recipients`, alerts CLI).
- New tests: `tests/test_document_identity.py`, `tests/test_deadline_document_id.py`, `tests/test_document_identity_ui.py`, plus cases in `tests/test_domain_models.py` and `tests/test_database.py`. Suite: 335 passed (was 268); mypy strict clean on 18 source files.

### 2026-12-02 — Prep Step 2: typed domain models
- New `app/domain/models.py` (stdlib only): `FieldStatus(str, Enum)` with the five contract statuses, and frozen dataclasses `FieldValue`, `Record`, `ExtractionResult`, `DocumentRef`. Each has `to_dict()` / `from_dict()` that round-trip today's dict shapes unchanged.
- `from_dict` is strict: an unknown status or key, a missing key or a wrong type raises `ValueError` naming `Class.key`; nothing is coerced. Keys some producers omit (`record_key`, `errors`, `processed_documents`, `tenant_id`) are omitted again on output; `total_records` is derived from `len(records)`.
- `DocumentRef` mirrors the `st.session_state.indexed_documents` entry (`id`, `chunks`, `pages`, `status`); the filename is passed separately as `DocumentRef.from_dict(name, data)`. It has an optional `tenant_id`; tenancy in config and tables is left for the `app/storage/` step.
- `pyproject.toml`: `app/domain` added to the strict mypy targets; `check_health.py` step 4/4 label updated (mypy clean on 18 source files).
- New `tests/test_domain_models.py` (52 offline tests): model unit tests, characterization against the real producers (`normalize_field`, `extract_structured_data`, `extract_for_documents`, `run_batch_extraction`, `merge_result`, `collect_payload`, `dataframe_to_records`) and a stdlib-only import guard. Suite: 268 passed (was 216).
- Not changed: no existing module imports `app.domain` yet; extraction code and public signatures are untouched.

### 2026-12-02 — Prep Step 1: reproducible environment, strict mypy gate, structured logging
- `requirements.txt` now holds only the direct runtime dependencies, each pinned (`streamlit==1.64.0`, the version the suite runs on); duplicates removed. `requirements-dev.txt` adds pinned `pytest`, `mypy`, `ruff` and the `types-python-dateutil` / `pandas-stubs` stubs.
- `pyproject.toml`: `mypy --strict` on `app/extraction`, `app/alerts` and `app/reporting/analytics.py` (34 errors fixed, no behaviour change; `tests/test_calculators.py` pins `compute_value` and expiry rules first); minimal ruff rule set (`E4`, `E7`, `E9`, `F`), 54 legacy findings left for a cleanup step. `check_health.py` has a fourth step that runs mypy and fails the gate on any typing error.
- Removed the process-wide `warnings.filterwarnings("ignore")` from `app/ai/gemini.py`; no import-time warnings appear under `-W default`. `pytest.ini` filters are unchanged.
- Replaced all 12 `print(` calls in `app/` with `logging`; new `app/logging_config.py` (`configure_logging()`, `LOG_LEVEL`), called from `app/alerts/run.py` and `render_ui()`. The alerts CLI now writes to stderr through logging. Recipient addresses are logged at INFO only in `--dry-run`; notifier simulations log them at DEBUG.
- New tests: `test_logging_config.py`, `test_logging_behaviour.py` (including the `python -m app.alerts.run` subprocess check), `test_no_print_no_global_warnings.py`, `test_calculators.py`. Suite: 216 passed (was 169).
- Known, not changed: `check_health.py` step 2 calls `init_db()` on the default database path; `app/ai/gemini.py` still imports `google.genai` outside `app/ai/providers/`.

### Phase 0–27 (Baseline MVP & Multimodal Core)
- پیاده‌سازی پایپ‌لاین RAG بدون فریم‌ورک‌های واسط (Framework-Free) با پایتون خالص، Google GenAI، ChromaDB و SQLite.
- پشتیبانی چندوجهی و چندفرمت: فایل‌های PDF دیجیتال و اسکن‌شده (PyMuPDF OCR)، اسناد Word (`.docx`)، تصاویر (Gemini Vision) و دفاتر کاری اکسل (`.xlsx`/`.xls`) با نگاشت ساختاریافته شیت‌ها و سطرها.
- استخراج داده‌های ممیزی سیستم مدیریت زیست‌محیطی ISO 14001 و تولید گزارش‌های سازمانی اکسل و ورد با امضاهای پویا و متادیتای شرکت.

### Step 1 — Modular Schema Registry
- انتقال کامل منطق دامنه به فایل‌های ساختاریافته در مسیر `schemas/*.json` (`iso_14001.json`, `energy_utility.json`, `hr_training.json`, `machinery_maintenance.json`, `fleet_fuel_expenses.json`, `general_documents.json`).
- پیاده‌سازی رجیستری در `app/extraction/registry.py` همراه با اعتبارسنجی نوع داده‌ها و محاسبات ریاضی قطعی در `app/extraction/calculators.py`.
- تبدیل `app/extraction/schemas.py` به یک Shim سازگار رو به عقب برای حفظ سلامت تست‌های قدیمی.

### Step 2 — UI Module Switcher & Review Roundtrip
- افزودن انتخابگر دامنه‌های عملیاتی در نوار کناری رابط کاربری (`🧩 Modulo / Standard Operativo`).
- پیاده‌سازی موتور چرخه بازبینی انسانی (`app/extraction/review.py`): ثبت ویرایش‌های دستی `st.data_editor` با وضعیت `EDITED` و محاسبه مجدد خودکار فرمول‌ها بدون ایجاد توهم.
- فیلتر بازیابی معنایی بر اساس اسناد سشن فعال و اعمال پاک‌سازی زباله‌های برداری.

### Step 3 — Scoped Exporters (Cross-Module Isolation)
- تفکیک قطعی ماژول‌ها در خروجی‌های رسمی اکسل و ورد از طریق `app/reporting/common.py` (`resolve_scope`).
- تضمین عدم نفوذ داده‌ها و شیت‌های ماژول‌های دیگر در گزارش نهایی (رفع آلودگی بین‌اسکیمایی).
- اعتبارسنجی ۱۰۰٪ موفق با تست اختصاصی `tests/test_reports.py::test_scoped_reporting_isolation`.

### Step 4 — Deadline Alerts Engine & Monitoring
- راه‌اندازی موتور قطعی استخراج سررسیدهای قانونی و ممیزی (`app/alerts/deadlines.py`) با شناسه‌های یکتای UUID5.
- موتور اسکن زمان‌بندی‌شده و دسته‌بندی آستانه‌های بحرانی (`app/alerts/scanner.py`) بر اساس روزهای باقی‌مانده.
- لایه پایداری SQLite (`app/alerts/store.py`) با سازوکار ضدهرزنامه و جلوگیری از ارسال تکراری (Deduplication).
- دیسپچر اعلان‌ها و کلاینت‌های استاندارد SMTP Email و Twilio SMS (`app/alerts/dispatcher.py`, `app/alerts/notifiers.py`).
- اضافه شدن تب «⏰ Scadenze & Monitoraggio» در UI و نقطه ورود CLI مستقل `app/alerts/run.py`.

### Step 5 — Dynamic Schema Registry & Extensibility
- تعمیم عملگرهای محاسباتی قطعی پایتون در `calculators.py`: پشتیبانی کامل از عملگرهای `ratio`، `sum`، `diff` و `product` بدون ریسک توهم هوش مصنوعی.
- پیکربندی پویای مدل استخراج برای هر ماژول اسکیما (`ModuleDef.model`) با پیش‌فرض `gemini-3.6-flash`.
- افزودن مکانیزم بازخوانی زنده کش رجیستری (`reload_registry`).
- ارتقای نرمال‌ساز تاریخ (`normalizer.py`) برای پشتیبانی هم‌زمان از اسناد انگلیسی و ایتالیایی.

### Step 6 — Central Configuration & Hot Reload
- ایجاد ماژول تنظیمات متمرکز `app/config.py` جهت اتصال یکپارچه متغیرهای محیطی به هسته سیستم.
- انتقال تمام ثوابت هاردکدشده مدل‌ها، چانکر و آستانه‌ها به کانفیگ مرکزی.
- تعبیه دکمه بازخوانی زنده اسکیماها (`🔄 Ricarica Schemi (Hot Reload)`) در سایدبار رابط کاربری بدون نیاز به راه‌اندازی مجدد Streamlit.
- یکپارچه‌سازی کامل مسیر دیتابیس SQLite در تمام ماژول‌ها از طریق `get_db_path()`.

### Step 7 — Pytest Suite, Robust Excel Parsing & Dynamic Tenant Profile
- یکپارچه‌سازی تمامی آزمون‌های مستقل در قالب فریم‌ورک استاندارد `pytest` تحت پوشه `tests/` همراه با فیکسچر ایزوله‌سازی خودکار دیتابیس (`conftest.py`).
- پیاده‌سازی موتور هوشمند تشخیص سربرگ اکسل (`_parse_excel_sheet`) و یکتاسازی نام ستون‌های تکراری جهت جلوگیری از خطای `Series is ambiguous`.
- خوانش سطرهای اکسل با اندیس موقعیتی `.iloc` جهت تضمین دریافت مقادیر اسکالر.
- حذف کامل اطلاعات هاردکدشده شرکتی؛ شروع هر نشست با فیلدهای کاملاً خالی و ذخیره‌سازی پویا در گزارش‌های خروجی اکسل و ورد.

### Step 8 — Platform Batch Pipeline & 4-Sheet Enterprise Report (v2.5)
- **موتور روتینگ قطعی و بدون توهم (`app/extraction/pipeline.py`):** نگاشت خودکار فایل‌های آپلود شده به ماژول/اسکیماهای متناظر بر اساس وزن‌دهی کلمات کلیدی (`strong_keywords`, `keywords`) و نام فایل در `schemas/*.json` بدون نیاز به تغییر سایدبار.
- **بازبینی و تصحیح انسانی روتینگ (Human-in-the-Loop):** امکان بازبینی و تغییر دستی مقصد هر سند در جدول تعاملی پیش از شروع استخراج.
- **استخراج دسته‌ای غیرمسدودکننده (Batch Pipeline):** استخراج هم‌زمان فایل‌ها با `ThreadPoolExecutor` (با ۳ ورکر موازی) و نمایش زنده وضعیت پیشرفت با `st.status` و `st.progress`.
- **مدیریت چرخه حیات اسناد و سررسیدها:** پیاده‌سازی پاک‌سازی خودکار رکوردهای اسناد حذف‌شده (`evict_document`) و غیرفعال‌سازی سررسیدهای منسوخ یا ویرایش‌شده در دیتابیس (`deactivate_missing_deadlines`, `deactivate_deadlines_for_document`).
- **خروجی اکسل چندشیته جامع پلتفرم (`app/reporting/platform_excel_exporter.py`):**
  - شیت ۱: `Dashboard & KPI` (آمار اسناد، سررسیدها و درصد انطباق)
  - شیت ۲: `Registro Documenti` (دفتر ثبت اسناد سازمانی با ستون‌های استاندارد و علت عدم تحلیل فایل‌ها)
  - شیت ۳: `Scadenze & Azioni` (رادار سررسیدهای اولویت‌بندی‌شده، روزهای باقی‌مانده و اقدامات لازم)
  - شیت ۴+: `Dati <Schema>` (شیت‌های تحلیلی با فرمت‌دهی شرطی اکسل، تاریخ‌های نیتیو و استایل سلول‌های محاسباتی)
- **گاردریل هشدارهای شبیه‌سازی‌شده:** محافظت از ثبت لاگ `sent` در صورت عدم تنظیم کلاینت‌های واقعی SMTP/Twilio (`notifiers.configured`).
- **تضمین تست خودکار:** افزوده شدن آزمون‌های جامع در `tests/test_pipeline.py` و تثبیت پایداری ۱۸ تست سبز.

### Step 8.5 — Architectural Hardening & Governance (v2.6)
- **فیلترینگ هوشمند سررسیدهای کهنه (`app/alerts/scanner.py`):** اعمال شرط `days_left < -max_overdue_days` جهت جلوگیری از بارگذاری و بررسی سررسیدهای بسیار قدیمی.
- **رفع نشت کانکشن SQLite (`app/alerts/store.py`):** بازنویسی `get_connection()` به صورت کانتکست منیجر استاندارد `@contextmanager` با `timeout=30`، کامیت خودکار و بستن حتمی کانکشن در بلوک `finally`.
- **فعال‌سازی سراسری حالت WAL در SQLite:** اجرای دستور `PRAGMA journal_mode=WAL;` در [database.py](file:///d:/ai-document-assistant/app/database/database.py) و [store.py](file:///d:/ai-document-assistant/app/alerts/store.py) جهت ممانعت قطعی از خطای `database is locked`.
- **پشتیبانی دوگانه از پورت‌های امن ایمیل (`app/alerts/notifiers.py`):** پشتیبانی توأمان از پروتکل SSL مستقیم (پورت 465 با `SMTP_SSL`) و TLS (پورت 587 با `starttls`) با رعایت کامل گاردریل شبیه‌سازی در غیاب سرور واقعی.
- **اصلاح بازنویسی استخراج دستی در UI (`app/ui/streamlit_app.py`):** به‌کارگیری `merge_result` در تب استخراج دستی (`tab_extraction`) به جای بازنویسی کامل دیکشنری، جهت حفظ سوابق استخراج‌شده از اسناد قبلی در سشن فعال.
- **دکمه ارسال هشدارهای واقعی در UI (فاز ۲ - `streamlit_app.py`):** نمایش وضعیت پیکربندی SMTP/SMS و افزودن دکمه «Invia Allerte Reali» با غیرفعال‌سازی هوشمند در صورت عدم کانفیگ و گزارش دقیق آمار ارسال، شبیه‌سازی و خطاها.
- **پاکسازی فایل‌های منسوخ و زائد (فاز ۳):** حذف کامل فایل `app/ui/platform_panel.py` و پاکسازی ارجاعات آن در مستندات جهت جلوگیری از انحراف کانتکست و بارگذاری ماژول‌های استفاده‌نشده.
- **اعتبارسنجی ورودی گیرنده جدید در UI (`app/ui/streamlit_app.py`):** اعتبارسنجی فرمت ایمیل و شماره تلفن پیش از ثبت، بررسی خروجی تابع `add_recipient` و نمایش پیام‌های دقیق خطا و موفقیت.
- **همگام‌سازی مدل پیش‌فرض استخراج با تنظیمات متمرکز (`app/extraction/registry.py`):** اتصال `DEFAULT_EXTRACTION_MODEL` به `app.config.GEMINI_MODEL` جهت حذف هاردکدینگ و پشتیبانی یکپارچه از تنظیم متغیرهای محیطی در `.env`.
- **توسعه تست‌های واحد و ایزوله (Mock Notification):** افزوده شدن تست‌های `test_scan_deadlines_max_overdue_days` و `test_dispatch_alerts_configured_mock` به `tests/test_alerts.py` جهت سنجش شاخه‌های ارسال موفق نوتیفیکیشن با مانکی‌پچ آفلاین و تثبیت پایداری ۲۰/۲۰ تست ۱۰۰٪ سبز.
- **تثبیت پایداری اسناد در رابط کاربری (`app/ui/streamlit_app.py`):** رفع باگ حذف ناخواسته اسناد و رکوردهای برداری هنگام جابه‌جایی بین صفحات ۵‌گانه یا کلیک روی دکمه‌های دانلود؛ جداسازی کامل وضعیت پایدار `indexed_documents` از چرخه موقت `file_uploader` و افزودن کنترل‌های صریح حذف سند (`remove_single_document`) و پاکسازی کامل.
- **پاکسازی یک‌کلیکی سررسیدها (`app/alerts/store.py` + `app/ui/streamlit_app.py`):** افزودن تابع `deactivate_all_deadlines()` (غیرفعال‌سازی نرم `active = 0` با حفظ کامل `alert_log` برای ممیزی)، تست آفلاین `test_deactivate_all_deadlines_clears_registry` و دکمه «Svuota registro scadenze» زیر جدول صفحه Scadenze & Allerte. تعداد تست‌ها: ۲۱/۲۱ سبز.
- **مدیریت و حذف گیرندگان اعلان‌ها (`app/alerts/store.py` + `app/ui/streamlit_app.py`):** افزودن توابع `deactivate_recipient_by_id`, `deactivate_recipient` و `deactivate_all_recipients` برای حذف تکی و پاکسازی یکجای گیرندگان فعال، پیاده‌سازی کنترل‌های حذف و انتخابگر در رابط کاربری بخش Destinatari، پوشش تست جامع `test_recipient_deactivation_and_reactivation` در `tests/test_alerts.py`. مجموع تست‌های سیستم: ۲۲/۲۲ سبز (۱۰۰٪ پاس).
- **مدرن‌سازی بصری و ارگونومی ناوبری سایدبار (`app/ui/theme.py`):** بازطراحی کامل استایل‌های `st.radio` در سایدبار به سبک Pill Tabs مدرن؛ فونت درشت‌تر (`1.15rem`، وزن ۶۰۰ تا ۷۵۰)، حذف دایره‌های رادیویی پیش‌فرض، موشن و شیفت افقی نرم هنگام Hover (`translateX(6px)` با سایه و پس‌زمینه ارگانیک `#EEF7E3`)، بردر و پس‌زمینه سبز شاخص برای تب فعال (`#E2F1D2` / `#8CC63F`) به همراه خط نشانگر عمودی (Accent line) و تست بدون خطای جابه‌جایی بین تمامی صفحات ۵‌گانه.
- **ارتقای اسکیمای مجوزهای زیست‌محیطی (`regulatory_authorization`) و موتورهای گزارش‌گیری (`layout.sheet_title` & `layout.word_sections`):** افزودن فیلدهای ظرفیت (`quantitativi_movimentabili`, `quantitativi_deposito`) بلافاصله بعد از کدهای EER، تفکیک شروط به دو فیلد `prescrizioni_con_scadenza` و `prescrizioni_tecnico_gestionali`، قانون تجمیع کل صفحات سند در یک رکورد واحد (Consolidated Record)، پشتیبانی از `sheet_title` سفارشی (`Dettagli File`) در اکسل و بخش‌های پویای جدول ۴ ستونی (`||`) و لیست شماره‌دار در Word (`app/reporting/word_exporter.py`) به همراه دکمه دانلود مستقیم Word در کنار اکسل در صفحه اول. مجموع تست‌ها: ۲۵/۲۵ سبز (۱۰۰٪ پاس).
- **موتور محاسبه قطعی تاریخ انقضای دوره‌های آموزشی (Deterministic Derived Dates for Training Certifications):** پیاده‌سازی لایه محاسبات انقضا (`app/extraction/calculators.py` و `normalizer.py`) با پشتیبانی از سال‌های کبیسه (`relativedelta`)، تطبیق انعطاف‌پذیر کلمات کلیدی، اعتبارسنجی Fail-fast اسکیما (`derived_dates`) در `app/extraction/registry.py`، و اتصال خودکار فیلدهای `CALCULATED` به موتور هشدارهای تقویمی سررسیدها (`app/alerts/deadlines.py`) مطابق الزامات توافقنامه ایالت-مناطق ایتالیا (Accordo Stato-Regioni) و استانداردهای دوره‌های سرپرستی (۲۴ ماه)، مدیریتی (۶۰ ماه)، تجهیزات/لیفتراک (۶۰ ماه)، آتش‌نشانی (۶۰ ماه) و کمک‌های اولیه (۳۶ ماه) بر روی هر دو اسکیمای `personnel_training` (در ماژول `iso_14001`) و `training_certificate` (در ماژول `hr_training` با نام شیت سفارشی `Attestati Formazione`). مجموع تست‌ها: ۳۳/۳۳ سبز (۱۰۰٪ پاس).
- **تزریق کانتکست ساختاریافته و قوانین شفافیت منشأ به چت با اسناد (Document Chat Structured Context & Provenance):** پیاده‌سازی `build_document_structured_context` در `app/ai/prompts.py` با پیمایش پویا بر روی `schema.fields` و `schema.computed`، تزریق خودکار اطلاعات رکوردهای استخراج‌شده/محاسبه‌شده اسناد فعال در تب `Document Chat` به `build_rag_prompt` قبل از تکه‌های متنی، و درج راهنمای شفافیت ممیزی داده‌ها (Provenance Guideline) جهت تفکیک دقیق داده‌های متن سند (`EXTRACTED`) از محاسبات قطعی بدون توهم سیستم (`CALCULATED`). مجموع تست‌ها: ۳۸/۳۸ سبز (۱۰۰٪ پاس).
- **انتقال کانتکست چت از UI به لایه دامنه و حذف متن اختصاصی دامنه از پرامپت عمومی (Governance — Principle 2 & 3):** منطق جمع‌آوری و فیلتر رکوردهای اسناد فعال که داخل حلقه رندر `streamlit_app.py` نشت کرده بود به تابع خالص `build_chat_structured_context(payload, active_documents)` در `app/ai/prompts.py` منتقل شد (خروجی: `ChatStructuredContext(text, guidelines)`؛ اسکیماهای ناشناخته پس از Hot Reload نادیده گرفته می‌شوند). جمله اختصاصی آموزش («corso senza scadenza / formazione generale») از `build_rag_prompt` حذف و به کلید declarative جدید `chat.guidelines` در اسکیماهای `training_certificate` و `personnel_training` منتقل شد؛ رجیستری آن را اعتبارسنجی می‌کند (`SchemaDef.chat_guidelines`) و پرامپت آن را در بخش مجزای «LINEE GUIDA SPECIFICHE DEL DOMINIO» (جدا از DOCUMENT CONTEXT) فقط برای اسکیماهای حاضر در کانتکست درج می‌کند. افزودن قانون شفافیت برای وضعیت `EDITED`. مجموع تست‌ها: ۴۱/۴۱ سبز (۱۰۰٪ پاس).
- **نوسازی UI/UX مطابق دیزاین سیستم inambiente (فقط لایه نمایش — `app/ui/theme.py` و بخش‌های نمایشی `streamlit_app.py`):** بنر هیرو با پس‌زمینه SVG (توربین بادی و شهر سبز) و شعار رسمی، قرص‌های شیشه‌ای Tenant/Version، ناوبری سایدبار به شکل کارت با Chevron و حالت فعال سبز، انتخابگر ماژول به سبک کارتی، کارت‌های شاخص داشبورد (کامپوننت `MetricCard`/`render_metric_cards`) و کادر بارگذاری فایل با دکمه «Sfoglia file». درصدهای روند ماهانه عمداً با عدد ثابت نمایش داده نمی‌شوند (تاریخچه واقعی وجود ندارد)؛ پارامتر `delta` آماده است.
- **ارتقای استایل دکمه‌های عملیاتی کلیدی (`app/ui/theme.py` + `app/ui/streamlit_app.py`):** پیاده‌سازی استایل مدرن و هماهنگ با دکمه بارگذاری برای دکمه‌های «Esegui analisi completa»، «Rigenera solo fascicolo»، «Elimina documento» و «Svuota tutto» با ارتفاع استاندارد `3.2rem`، پدینگ سخاوتمندانه، تایپوگرافی خوانا (وزن ۷۵۰، لتر اسپیسینگ منفی)، سایه‌های نرم و بازخورد لمسی (Hover/Active Transition) به همراه هم‌ترازسازی فیلد انتخابگر سند (`min-height: 3.2rem`). مجموع تست‌ها: ۴۷/۴۷ سبز (۱۰۰٪ پاس).
- **تفکیک ردیف‌های EER در اکسل پلتفرم و نام/نشانی کامل شرکت (`schemas/iso_14001.json` + `app/reporting/expansion.py` + `app/reporting/platform_excel_exporter.py`):** کلیدهای جدید `layout.excel_expand` (فیلد کد، regex کد، فیلدهای per-code با `unit_label`) و `layout.hide_status_column` با اعتبارسنجی در `registry._parse_schema`؛ شیت «Dettagli File» برای هر کد EER یک سطر مستقل می‌سازد (مقدار عددی + ستون «U. di misura» برای movimentabili و deposito + «Operazioni di trattamento»؛ پارس منعطف جداکننده‌ها، اعداد ایتالیایی و کدهای `*`)، ستون «Stato» این شیت و ستون «Note» شیت Registro Documenti حذف شد. فیلدهای `ragione_sociale` و `sede_indirizzo` به سه اسکیمای ISO 14001 اضافه شدند و ستون‌های Azienda/Sede از سند خوانده می‌شوند (پروفایل فقط fallback). مجموع تست‌ها: ۶۵/۶۵ سبز.
- **تحلیل سری زمانی مصرف و هزینه با نمودار (`app/reporting/analytics.py` + `app/reporting/charts.py` + بلوک `analytics` در اسکیماها):** تجمیع قطعی و ریاضی رکوردهای `energy_bill`، `fuel_expense`، `utility_consumption` و `vehicle_fuel` بر اساس سال/ماه (پارس دوره‌های متنی/بازه‌ای/تاریخی، فقط وضعیت‌های معتبر، بدون تخمین؛ بازه‌های بلندتر از `max_span_months` کنار گذاشته و شمرده می‌شوند، ماه‌های بدون داده `None` می‌مانند)، جمع سالانه، میانگین ماهانه، ماه اوج و مقایسهٔ YoY فقط روی ماه‌های مشترک دو سال؛ نمودار میله‌ای گروهی/انباشته با matplotlib (Agg، PNG، پالت inambiente)؛ شیت «Trend & Analisi Consumi» در اکسل و بخش «Analisi Grafica dei Consumi e Trend Economico» در Word فقط در صورت وجود داده (Graceful Fallback). وابستگی `matplotlib` به‌درخواست صریح به `requirements.txt` افزوده شد. مجموع تست‌ها: ۹۷/۹۷ سبز.
- **نوارهای پیشرفت قطعی با درصد واقعی (`app/ui/theme.py` + `app/ui/streamlit_app.py`):** جایگزینی نشانگرهای نامعین/ضرباندار در سه عملیات: (۱) ایندکس دسته‌ای اسناد با پیام «Elaborazione: documento 2 di 4 (50%) — …» و پیشرفت واقعی مرحله‌به‌مرحله درون هر سند (`process_single_document(file, on_step=…)`)؛ (۲) «Avvia estrazione strutturata» با کال‌بک اختیاری `on_progress` در `extract_for_documents` (امضای قبلی بدون تغییر) و ۱۰٪ پایانی برای تجمیع/اعتبارسنجی؛ (۳) پایپ‌لاین پنج‌مرحله‌ای ۲۰/۴۰/۷۰/۹۰/۱۰۰٪ با برچسب ایتالیایی زیر نوار برای «Esegui analisi completa» و «Rigenera solo fascicolo» (مرحلهٔ ۴٪۹۰ واقعاً Word را می‌سازد و به‌صورت snapshot هم‌زمان با Excel در `ss.platform_docx` نگه می‌دارد، بنابراین دیگر در هر rerun دوباره ساخته نمی‌شود). استایل `[data-testid="stProgress"]`: ارتفاع ۱۰px، گوشه‌های کامل، گرادیان `#8CC63F→#7DB531`، ریل `#EBF0E6`، انیمیشن `0.35s`؛ روی Streamlit 1.50 و 1.64 راستی‌آزمایی شد. مجموع تست‌ها: ۱۱۳/۱۱۳ سبز.
- **رفع خطای نمودار روند برای سوخت ناوگان + نمودار در اکسل تک‌ماژول (`app/extraction/normalizer.py`، `app/reporting/analytics.py`، `charts.py`، `excel_exporter.py`، `schemas/iso_14001.json`):** علت ریشه‌ای: `normalize_date` بخش زمان را نمی‌شناخت (`2025-01-01 00:00:00` ← وضعیت UNCERTAIN) و تحلیل آن رکوردها را حذف می‌کرد؛ اکنون بخش زمان (ISO/Excel datetime/منطقه‌ زمانی) حذف می‌شود و `parse_period` برای فیلد دوره حتی رکوردهای UNCERTAINِ قبلی را از متن خام می‌خواند (فقط تاریخ‌های واقعاً موجود در تقویم؛ ۳۱/۰۲ رد می‌شود). نبود هزینه (`importo_eur`) فقط ماتریس هزینه را حذف می‌کند و ماتریس `litri` ساخته می‌شود. نمودار برای چند سال × چند بُعد: برای هر ماه یک ستون به‌ازای هر سال که بر اساس بُعد (مثلاً پلاک) انباشته است و سال زیر ستون نوشته می‌شود (بیش از ۸ بُعد در مجموع ادغام می‌شود). شیت «Trend & Analisi Consumi» اکنون در `create_styled_excel_report` (خروجی تک‌ماژول) نیز درج می‌شود (`write_trend_sheet`). مسیریابی قبض آب (acquedotto، servizio idrico، H2O، consumi idrici، mc/m3، fognatura…) به `utility_consumption` به‌جای `energy_bill`. مجموع تست‌ها: ۱۳۳/۱۳۳ سبز.
- **تشخیص ارسال اعلان‌ها + تغییر نام صفحه به «Avvisi» + ریزش (pro-rata) قبوض چندماهه (`app/alerts/dispatcher.py`، `notifiers.py`، `app/ui/streamlit_app.py`، `app/reporting/analytics.py`):** علت «غیرفعال/بی‌اثر بودن» دکمه: وقتی `SMTP_HOST` تنظیم نباشد (پیش‌فرض `localhost`؛ فایل `.env` روی Streamlit Cloud وجود ندارد) هر دو کانال «Non configurato» می‌شد و دکمه بی‌صدا disabled بود؛ همچنین با نبود سررسید/گیرنده/عبور از آستانه، ارسال بی‌صدا هیچ‌کاری نمی‌کرد. اکنون تابع خالص `check_dispatch_readiness()` همهٔ علت‌ها را به ایتالیایی گزارش می‌کند (بدون ارسال و بدون نوشتن در DB)، دکمهٔ «Invia avvisi» همیشه فعال است و در صورت مانع توضیح می‌دهد، نام متغیرهای محیطی لازم و پیام خطای واقعی هر ارسال ناموفق (`dispatch_alerts(errors=[…])`) نمایش داده می‌شود و برچسب‌های dry-run «da inviare» شد. منوی «Scadenze & Allerte» به «Avvisi» و عنوان صفحه «Monitoraggio Scadenze & Avvisi» تغییر کرد (state قدیمی ناوبری مهاجرت می‌شود). در تحلیل روند، قبض چندماهه (≤ `max_span_months`) به‌جای ماه پایانی، به‌طور مساوی (value/N) بین همهٔ ماه‌های پوشش‌داده‌شده تقسیم می‌شود و یادداشت «valori ripartiti pro-quota sui mesi di competenza» در Excel/Word درج می‌شود. مجموع تست‌ها: ۱۴۷/۱۴۷ سبز. توجه: فایل `app/alerts/email_service.py` وجود ندارد؛ منطق SMTP در `notifiers.py` است.

---

## Strategic Architecture Roadmap (From MVP to Fully On-Prem):

### 🟢 PHASE 1: Feature-Complete Enterprise MVP (Current Status: ~95% Complete)
- Stack: Streamlit UI + Google Gemini Flash/Vision + ChromaDB (Local Persistent) + SQLite (WAL mode).
- [x] Framework-free pure Python multimodal RAG pipeline (PDF, Scanned Vision OCR, DOCX, XLSX smart header mapping, Images).
- [x] Schema-driven registry (`schemas/*.json`) across 6 corporate compliance domains.
- [x] Deterministic calculation engine (numeric `computed` + rule-based `derived_dates` with leap-year protection).
- [x] Audit-proof scoped deliverables (Platform 4-Sheet Excel Exporter + Custom Word Staged Sections & Sign-offs).
- [x] Compliance deadline monitoring & alert dispatcher with simulation guardrails (UUID5, Deduplication, SMTP/SMS).
- [x] Structured context & provenance transparency rules in RAG document chat.
- [x] UI/UX Alignment: Streamlit frontend modernized to the inambiente design system — SVG hero banner (wind turbines + green city, official slogan, frosted-glass tenant/version pills), card-style sidebar navigation with chevrons and card-style module selector, dashboard metric cards, styled file dropzone (`app/ui/theme.py`, presentation-only; verified in a real browser at desktop and narrow widths).
  - [ ] Month-over-month trend lines on the metric cards (e.g. "+12% rispetto al mese scorso"): the card component already supports `delta`, but it is intentionally not fed until real historical counters are persisted (no hardcoded figures).
- [ ] Immediate production tuning (operational checklist):
  - [ ] Configure real SMTP / Twilio SMS credentials in `.env` (`SMTP_*`, `TWILIO_*`) so alerts stop running in simulation mode.
  - [ ] Schedule the daily alert scan (Windows Task Scheduler / cron) running `python -m app.alerts.run`.
  - [ ] Incrementally tune routing keywords in `schemas/*.json` as more real company documents are collected.

### 🟡 PHASE 2: Scale & Internal Legal Knowledge Base (3–9 Months)
- **Decoupled Async Architecture:** FastAPI backend with Celery/Redis for non-blocking batch extraction and background processing.
- **Enterprise Storage & Schemas:** PostgreSQL migration with strict Pydantic payload models and hierarchical child schemas for line-item conditions (`prescrizioni_con_scadenza`).
- **Hybrid Retrieval Engine:** Combine BM25 keyword matching with dense vector retrieval (Hybrid Search) for high-precision retrieval of legal articles and EER codes.
- **Internal Compliance & Regulatory Database:** Dedicated repository storing company authorizations, past audits, and statutory texts (D.Lgs. 81/08, D.Lgs. 152/06, DM 02/09/2021) as local ground-truth for all extractions and calculations.
- **Access Control & Telemetry:** Role-Based Access Control (RSGA / Technical Director / Auditor), SSO/LDAP integration, Prometheus metrics, and automated daily expiry daemon digests.
- **Next priorities (set 2026-12-08):** alert outbox and per-tenant scheduler, ADR-009 in `DECISIONS.md` (API authentication / RBAC done, ADR 0009; PostgreSQL row-level security done, ADR 0010; concurrency done, ADR 0011; SSO / LDAP in the UI is open).

### 🔵 PHASE 3: Sovereign — Fully On-Premises GPU Architecture (12 Months)
- **Zero Document Egress (Data Sovereignty):** 100% offline, on-premises deployment with 0 external tokens escaping the enterprise perimeter.
- **Target Hardware & Serving Stack:** Single 24 GB VRAM GPU (RTX 4090 / RTX A5000), served via vLLM or Ollama.
- **Local Model Suite:**
  - LLM: Qwen 2.5 14B (4-bit quantized) for extraction and reasoning.
  - Vision / OCR: Qwen2-VL for high-fidelity scanned document transcription.
  - Embeddings: BGE-M3 local dense/sparse multilingual vector embeddings.
- **Drop-in Cut-Over:** Preserves exact same chunking strategy, JSON schemas, review grid, and exporters; swaps only the AI adapter layer with health-check fallback.
