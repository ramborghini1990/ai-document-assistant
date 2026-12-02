# ADR 0001: Service and storage layers before FastAPI

- Date: 2026-11-01
- Status: proposed

## Context
Phase 1 domain code (`app/extraction`, `app/alerts`, `app/reporting/analytics.py`) is pure and well
tested. Working state lives in `st.session_state` (`app/ui/streamlit_app.py` `initialize_session`),
documents are keyed by filename (`app/rag/vectorstore.py:47-53`, `app/alerts/deadlines.py:9-12`), and
part of the orchestration is still in the UI (`process_single_document`, the chat flow, KPI day counts).

## Decision
Before any FastAPI code, introduce `app/domain/models.py` (frozen dataclasses mirroring today's dicts),
`app/storage/` (repository Protocols, SQLite implementation) and `app/services/` (use-cases). Streamlit
calls services. FastAPI routers and Celery tasks will later call the same services. Documents are
identified by `document_id`; `source_document` stays as a display name.

## Consequences
- The API becomes a thin adapter; the 147 existing tests keep testing the unchanged domain.
- Every service needs its own tests in `tests/services/`.
- Additive DB columns (`document_id`, `tenant_id`) need a small migration step in `init_db`.
- Multi-tenant from day one (user decision, 2026-11-01): `tenant_id` on every table, vector collection
  and repository call. Cloud SaaS uses one tenant per client; an isolated on-prem install uses a
  configured default tenant id, so the same code serves both.

## Document identity (Prep Step 3, 2026-12-02)
Decided with the user: every upload gets a fresh random `document_id` (uuid4), even when the file bytes
are identical to another upload, so two users can never share, overwrite or delete each other's data.

- Where it lives: chunk metadata in Chroma (`document_id`), extracted records (`source_document_id`),
  `deadlines.source_document_id` (additive nullable column, migrated in `ensure_alert_tables`) and the
  `documents.id` row. `source_document` / `document_name` stay display names.
- Deadline ids: records that carry `source_document_id` use new key spaces (`rkd|…`, `did|…`) built from the
  upload id, not from the file name. Records without it keep their exact legacy ids (pinned by tests).
- Scoped operations: removal, retrieval and stale-deadline deactivation take ids. An empty id list means
  "nothing", never "everything", and an id-scoped call never falls back to the file name. The by-name
  variants remain only for legacy data and are not used by the UI.
- No backfill: chunks and deadlines stored before this step have no id and are never matched by name.
- **Re-upload behaviour (accepted consequence):** uploading the same file again in a later session creates a
  new `document_id`, hence new deadline ids. The `alert_log` de-duplication history of the previous upload does
  not carry over, and the previous upload's deadlines stay active until that document is removed. The same
  obligation can therefore be alerted twice until the old one is removed. A deterministic id (for example
  `uuid5(tenant, content hash)`) would avoid this but would merge identical files of different users, so it was
  rejected for now; revisit it together with the tenant step.
- Hand-added review rows: a row with no original behind it inherits the `source_document_id` of the session
  document it names, only when that name maps to exactly one upload id; otherwise it stays id-less (the name is
  never used to guess one).
- Known layering debt (invariant review, WARN): the UI still generates the id (`uuid4`), loops over the
  session's documents to call `remove_document_from_chromadb`, and calls the alerts store directly in
  `process_single_document`, `remove_single_document` and `_reset_vector_index_callback`. This follows the
  existing pre-service pattern and moves into `app/services/` (`ingest_document`, remove and reset use-cases)
  during the service-layer extraction step; see the service inventory below.
- Still global on purpose (until the services use the tenant-scoped repositories, see "Storage layer" below):
  `deactivate_all_deadlines`, `deactivate_all_recipients`, the alerts CLI, and `clear_chroma_collection` (no longer
  called by the UI). The new column is not tenant-scoped.

## Storage layer (Prep Step 4, 2026-12-02)
Implements the `app/storage/` part of this ADR under the tenancy decision ADR-012 (`DECISIONS.md`; it lives
there, not in `docs/adr/`). Nothing calls the repositories yet: the UI, the pipeline and the alerts CLI still use
the legacy functions, and wiring them in belongs to the service-extraction step.

- **Contents:** Protocols `DocumentRepository` (with persisted page text), `ExtractionRepository`,
  `ReviewRepository`, `DeadlineRepository` in `protocols.py`; SQLite implementations (`sqlite_*.py`) on scoped
  connections (`connection.py`); `ensure_storage_tables()` in `schema.py`; `build_sqlite_repositories()` in
  `factory.py`. `app/storage` is in the strict mypy targets and imports only stdlib, `app.config` and `app.domain`.
- **Tenancy:** `DEFAULT_TENANT_ID` (env var, default `"default"`, read per call by `get_default_tenant_id()`; a set
  but blank value is an error). Every repository method takes keyword-only `tenant_id: Optional[str] = None`:
  `None` resolves to the default, a blank value raises. A row of another tenant behaves as missing and is never
  overwritten.
- **Schema (additive only):** new tables `document_pages`, `extraction_results`, `extraction_records` and
  `review_events`, each with `tenant_id NOT NULL`; nullable `tenant_id` (plus `documents.removed_at`) on the
  legacy `documents` and `deadlines`. Rows with no tenant are stamped with the default tenant each time
  `ensure_storage_tables()` runs and existing tenants are never overwritten. Until the next run, rows written by the
  legacy writers (`create_document`, `upsert_deadline`) have a NULL tenant and are invisible to the repositories.
  The helper is called from `tests/conftest.py` and from `check_health.py` step 2 (which, as before, runs against the
  default database path).
- **Document removal (decided):** `mark_removed` soft-deletes the document row (`removed_at`) and hard-deletes its
  page text and extraction records in the same transaction. `review_events` are kept. Deactivating the document's
  deadlines remains the caller's duty (`DeadlineRepository.deactivate_for_document`, AGENTS.md Principle 5).
- **Audit trail (decided):** `review_events` is append-only (database triggers reject UPDATE and DELETE; the
  Protocol has no such operation). Each event stores the old and new `FieldValue`, a caller-supplied non-blank
  `reviewer_id` (no default, no fallback until RBAC/SSO exists in Phase 2) and a UTC ISO-8601 timestamp from an
  injectable clock (a naive datetime is rejected). Events outlive the document.
- **Deadline ids (decided):** the existing primary key `deadlines.id` is kept. An id owned by another tenant (or by
  no tenant yet) raises `DeadlineIdConflict` and the row is left untouched. New ids already embed the upload id;
  legacy name-based ids could collide across tenants, which only matters once a second tenant exists.
- **Atomicity (decided):** each repository call is one transaction. Saving a reviewed extraction and its audit events
  are separate calls; a shared unit of work is deferred to `app/services/`, where the service writes the audit event
  first so a crash can over-report an edit but never lose one.
- **Extraction semantics:** `save_result` replaces the set of a (tenant, document, schema) atomically and stores it as
  given: no recalculation, no status change. Every record must already carry `source_document_id == document_id`
  (never stamped or guessed here). Merging with earlier results (`merge_result`) is the service's job.
- **Still global (unchanged, so not safe for several tenants yet):** `get_active_deadlines` (used by the dispatcher,
  the scanner and the UI), `deactivate_all_deadlines`, `deactivate_all_recipients`, the alerts CLI and
  `clear_chroma_collection`. The tenant-scoped repository methods replace them when the services are wired in. A
  single-company install, one tenant, is unaffected.
- **Follow-ups, deliberately not done here:**
  - `users`, `conversations`, `messages`, `alert_log`, `alert_recipients` and `company_profile` have no `tenant_id`.
  - `company_profile` (`CHECK (id = 1)` singleton) and `alert_recipients` (`UNIQUE(channel, address)`) need a table
    rebuild to become per-tenant: a dedicated step.
  - Chroma collections do not carry the tenant yet (ADR-012 requires it): a separate step, together with the
    embedding-dimension rule.
  - `app/alerts/store.get_connection`, `database.get_db_connection` and `storage.connection` are three copies of
    the same idea; the legacy ones go away when their callers move to the repositories.

## Findings F1–F16
See the architecture review document (section 1) for the full table with file:line evidence.

## Service inventory
| Service function | Replaces | Status |
|---|---|---|
| `ingest_document` | `streamlit_app.process_single_document` | todo |
| `answer_question` | chat block in `streamlit_app.render_ui` | todo |
| `dashboard_kpis` | KPI day counts in `streamlit_app.render_ui` | todo |
| `build_platform_report` | `_build_platform_report`, `_build_platform_word` | todo |
| `run_extraction` | manual extraction block + `render_platform_pipeline` | todo |
