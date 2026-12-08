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
- Known layering debt (invariant review, WARN; **resolved in Prep Step 5**): the UI still generates the id (`uuid4`), loops over the
  session's documents to call `remove_document_from_chromadb`, and calls the alerts store directly in
  `process_single_document`, `remove_single_document` and `_reset_vector_index_callback`. This follows the
  existing pre-service pattern and moves into `app/services/` (`ingest_document`, remove and reset use-cases)
  during the service-layer extraction step; see the service inventory below.
- Still global on purpose (until the services use the tenant-scoped repositories, see "Storage layer" below):
  `deactivate_all_deadlines`, `deactivate_all_recipients`, the alerts CLI, and `clear_chroma_collection` (no longer
  called by the UI). The new column is not tenant-scoped.

## Storage layer (Prep Step 4, 2026-12-02)
Implements the `app/storage/` part of this ADR under the tenancy decision ADR-012 (`DECISIONS.md`; it lives
there, not in `docs/adr/`). Since Prep Step 5 the services (and through them the UI) use the repositories; the
pipeline module and the alerts CLI still use the legacy functions.

- **Contents:** Protocols `DocumentRepository` (with persisted page text), `ExtractionRepository`,
  `ReviewRepository`, `DeadlineRepository` in `protocols.py`; SQLite implementations (`sqlite_*.py`) on scoped
  connections (`connection.py`); `ensure_storage_tables()` in `schema.py`; `build_sqlite_repositories()` in
  `factory.py`. `app/storage` is in the strict mypy targets and imports only stdlib, `app.config` and `app.domain`.
- **Tenancy:** `DEFAULT_TENANT_ID` (env var, default `"default"`, read per call by `get_default_tenant_id()`; a set
  but blank value is an error). Every repository method takes keyword-only `tenant_id: Optional[str] = None`:
  `None` resolves to the default, a blank value raises. A row of another tenant behaves as missing and is never
  overwritten.
- **Schema (additive only, one exception in the addendum below):** new tables `document_pages`, `extraction_results`,
  `extraction_records` and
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

### Addendum (2026-12-03): upgrade of a legacy `document_pages` table
An existing SQLite install held an older `document_pages` table (`document_id, page_number, text, is_scanned`).
`CREATE TABLE IF NOT EXISTS` kept it, so the repository could not use it and the PostgreSQL migration refused the
source. Decided with the user:

- `ensure_storage_tables()` renames it to `document_pages_legacy`, creates the current table and copies the pages in
  one `BEGIN IMMEDIATE` transaction. This is the one approved non-additive schema change.
- A page takes the tenant of its document, `page_index` follows `page_number`, and `is_scanned` moves into
  `extra_json` (`NULL`: no key). Text is copied unchanged.
- Never guess: an unknown layout, an existing `document_pages_legacy`, a page without a document, a document without
  a tenant or a value the current table cannot hold as stored refuses the whole upgrade, so the start fails.
- Pages of removed documents are not copied and are deleted from the legacy table. `mark_removed` deletes the
  document's rows from it too (AGENTS.md Principle 5).
- `document_pages_legacy` has no `tenant_id`, an exception to "every table carries `tenant_id`". No repository reads
  it. The only access after the upgrade is that delete, which runs after the document was found under the caller's
  tenant (`documents.id` is the primary key).
- Limits: the PostgreSQL migration does not copy the legacy table, and a removal on PostgreSQL does not reach the
  SQLite file, where the old page text stays. Dropping the table is a later, separate step.

### Addendum (2026-12-04): the remaining global tables
The `tenant_id` follow-ups for `conversations`, `messages`, `alert_log`, `alert_recipients` and `company_profile`,
and the "still global" notes about them, are closed by ADR 0007. `users` (SQLite) and the Chroma collections remain.

## Findings F1–F16
See the architecture review document (section 1) for the full table with file:line evidence.

## Service layer (Prep Step 5, 2026-12-02)
`app/services/` holds the use-cases; `app/ui/streamlit_app.py` now reads widgets, calls services and renders (a test
scans its imports: only `app.ui`, `app.services`, `app.logging_config`). Decided with the user:

- **Workspace scope:** a session owns a list of `document_id`s (`st.session_state.document_ids`). The repositories hold
  the content; nothing is restored after a browser refresh because there is no stable user identity before SSO (Phase 2).
- **Session state is now only:** user / conversation ids, `document_ids`, `processing_errors` (files that could not be
  read), widget choices (`active_module`, `editor_version`, `export_fields`), `routing_overrides` and `routed_to`
  (pipeline bookkeeping keyed by document id, handed to the service and returned in `ExtractionOutcome`), the last
  `ReportBundle` and the last dispatch result. A test forbids the old keys (`extracted_data`, `reviewed_data`, ...).
- **Context and ports:** every service takes a `ServiceContext` (repos, tenant, user, injectable clocks, `extract_fn`) and
  reaches models and the vector index through ports (`ports.py`); `adapters.py` wraps today's Gemini / Chroma / loader
  helpers and the legacy SQLite tables (users, conversations, company profile), `bootstrap.py` is the composition root.
  `app/ai/providers/` (Phase 3) replaces the adapters without touching a service. Deviation from the first plan:
  conversations, profile and recipients are plain adapter / store functions, not ports (they run on SQLite under
  `isolated_database` in tests).
- **Persistence model:** extraction results are stored per (document, schema) and are the *current* truth: a saved
  review replaces them, `review_events` keep the history. `load_payload` rebuilds the aggregated
  `{module: {schema: result}}` view the exporters and the chat use. There is no per-schema delete in the repository, so
  evicting a document from a schema saves an empty result (ignored on read).
- **Import isolation:** every SDK-backed import in `adapters.py` is lazy and the default extractor is injected
  (`LegacyExtractor`, `ServiceContext.extract_fn` is required), so importing `app.services.*` loads neither
  `google.genai`, `chromadb` nor `streamlit` (a subprocess test guards it). To get there `app/extraction/extractor.py`
  resolves `generate_structured_json` through a module-level wrapper that imports `app.ai.gemini` on first call
  (same name, so tests that patch it are unaffected). `app.extraction.extractor` is in the adapter-only import list.
- **Extraction:** the manual path now uses `run_batch_extraction(max_workers=1)` instead of `extract_for_documents` (one
  code path, injectable `extract_fn`). Every record is checked in the worker (`source_document_id` equals the upload id,
  strict `Record.from_dict`); a record that fails the check fails its document with the message as its error, the id is
  never stamped. A failing document replaces its previous result for that schema with the error (as `merge_result` did).
  Every EDITED value that a replacement throws away (re-extraction, failed re-extraction, eviction after a route
  change) is first appended to the audit trail with reason `reextracted` / `route_changed` (new value: the re-extracted
  field of the record with the same `record_key`, else MISSING); a blank reviewer refuses the replacement.
- **Review:** `save_review_grid` writes audit events first, then the result, only for documents that changed; an
  unchanged grid writes nothing. A row added by hand must name one live workspace document (UI: `source_document` is a
  selectbox) and gets that document's id; otherwise `ReviewRejected`. Added / deleted rows are audited field by field with
  reason `row_added` / `row_deleted` (deleted: new value MISSING). `reviewer_id` is the session `user_id`, an anonymous
  placeholder until SSO / RBAC (Phase 2); a blank reviewer refuses the save before any write.
- **Behaviour changes (approved):** the company profile is loaded from the database at start (it was saved but never read
  back); re-extracting one document keeps the manual edits of the others in the same schema; the deadline register, the
  KPIs and the sync are tenant-scoped through `repos.deadlines`. Every deadline write goes through the repository
  (rows written by the legacy writers have no tenant and are invisible to it).
- **Still global (no tenant), wrapped unchanged:** alert recipients and the alert log, the dispatcher's read of the
  deadlines, `company_profile`, users / conversations / messages, Chroma collections.
- **Uploads:** the UI remembers which uploader files it has handled (`handled_uploads`, by file id), so a removed
  document is no longer re-indexed from the still-filled uploader. One name = one document: a second file with a name
  that is already in the workspace (also inside one batch) is not ingested and is reported under "File ignorati".
  `AmbiguousDocumentNames` is caught where a service can raise it.
- **Known debt (reviewer WARN/INFO, accepted):** the legacy pipeline and exporters are keyed by display name, so
  services bridge name -> id (collisions are refused); `dashboard_kpis` does the day arithmetic that belongs in
  `calculators.py`; `disallow_untyped_calls = false` for `app.services.*` until the exporters and `database` are typed;
  grid rows are paired with stored records by position (`_rid`); the default module id `iso_14001` in the UI is
  inherited; the chunker keeps a whitespace-only short page as a chunk.
- **Not verified here:** a click-through with a real PDF needs the Gemini API (embeddings, extraction); the UI is covered by
  `AppTest` flows on fake ports (`tests/test_ui_smoke.py`, `tests/services/test_service_ui_flow.py`).

## Service inventory
| Service function | Replaces | Status |
|---|---|---|
| `ingestion.ingest_document` / `remove_document` / `reset_workspace` / `list_workspace` | `process_single_document`, `remove_single_document`, `_reset_vector_index_callback` | done |
| `chat.answer_question` (+ `start_session`, `new_conversation`, `history`) | chat block in `render_ui` | done |
| `dashboard.dashboard_kpis` | KPI day counts in `render_ui` | done |
| `reports.build_platform_report` / `build_module_exports` | `_build_platform_report`, `_build_platform_word`, export block | done |
| `extraction.run_manual_extraction` / `run_pipeline_extraction` / `load_payload` | manual extraction block, pipeline run | done |
| `review.review_grid` / `save_review_grid` | review data-editor block | done |
| `routing.plan_routes` / `reconcile_routes` / `list_route_options` | `_route_labels`, routing grid logic | done |
| `deadlines.sync_deadlines` / `clear_registry` | `sync_deadlines_to_db` call sites, registry button | done |
| `alerts.*` | Avvisi page (recipients, channels, dispatch) | done |
| `profile.load_profile` / `save_profile`, `catalog.*` | profile page, registry imports | done |

## Addendum (2026-12-08): audit and result in one transaction
Review saves and re-extraction now write the audit events and the result together (`replace_results`, ADR 0011), instead
of "audit first, then the result".
