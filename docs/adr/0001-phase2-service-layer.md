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
- Still global on purpose (until the `tenant_id` storage step): `deactivate_all_deadlines`,
  `deactivate_all_recipients`, the alerts CLI, and `clear_chroma_collection` (no longer called by the UI).
  The new column is not tenant-scoped.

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
