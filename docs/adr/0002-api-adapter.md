# ADR 0002: FastAPI adapter over the service layer

- Date: 2026-12-02
- Status: accepted (decisions confirmed with the user on 2026-12-02)

## Context
ADR 0001 (Prep Step 5) moved every use-case into `app/services/`; the Streamlit UI only calls it. Phase 2 needs a
network transport over the same use-cases. Constraints that shape it:

- The services are keyed by `document_id` and take an explicit id list; they never list "everything"
  (`app/services/CLAUDE.md`).
- `tenant_id` is carried by every repository call (ADR-012), but alert recipients, the alert log, the dispatcher's
  read of the deadlines, `company_profile`, users / conversations / messages and the Chroma collections are still
  installation-wide (ADR 0001 "Still global").
- A reviewer identity is mandatory for the audit trail and has no default (ADR 0001, Storage layer).
- There is no authentication, SSO or RBAC yet.

## Decision
`api/` (repo root, `uvicorn api.main:app`) is a thin, synchronous, stateless FastAPI adapter. It imports only
`app.services.*` and `app.logging_config`; a test scans the imports. Every endpoint is one service call plus DTO
conversion.

- **Context per request** (`api/deps.py`): the base `ServiceContext` is built once (lazily) by
  `build_default_context()`; each request gets `dataclasses.replace(base, tenant_id, user_id, reviewer_id)`.
  `create_app(context_factory)` lets tests inject fakes.
- **Identity headers.** `X-Tenant-ID`: absent = the configured default tenant (`tenant_id=None`); blank or malformed
  (`[A-Za-z0-9._-]{1,64}`) = 400, never a fallback. `X-Reviewer-ID`: no default; endpoints that write on someone's
  behalf (upload, document removal, review save, chat, recipients, profile, clearing the registry, a live dispatch) answer 400
  `missing_reviewer` before any service runs. The reviewer is also the `users` row that owns documents and
  conversations (`identity.ensure_user`).
- **Trust model (decided).** Both headers are unauthenticated claims. Anyone who can reach the API can act as any
  tenant and any reviewer. Run it on localhost or behind a trusted gateway that authenticates callers and sets the
  headers; do not expose it to the internet. SSO / RBAC replaces the headers in a later step (the dependencies in
  `api/deps.py` are the only place that changes).
- **Scope is explicit (decided).** Every call that works on documents takes a non-empty `document_ids` list (422 when
  empty, duplicates collapsed). `GET /v1/documents` is the only tenant-wide listing. Ids that are unknown, removed or
  of another tenant are skipped by the services; when none is live the answer is 404 `no_documents`.
- **Installation-wide stores (decided).** The routers of alerts, company profile, chat and the report exports (which
  embed the profile) answer 403 `tenant_not_supported` for any tenant other than the default one, until those stores
  get a `tenant_id`. Deadlines, KPIs, documents, extraction, review and the catalog are tenant-scoped and open to all
  tenants. A conversation is "not found" for any reviewer other than its creator.
- **Pipeline extraction (decided).** `routed_to` (document id -> route of the last run) is session bookkeeping the
  services expect from their caller. `POST /v1/extraction/pipeline` takes it as an optional body field and returns the
  updated mapping; the client passes it back on the next call. A wrong value can only evict results of a route it
  names, and every discarded EDITED value is audited with the reviewer.
- **Errors.** One envelope `{"error": {"code", "message", "details"}}`. `NotFound` / `NoDocuments` 404;
  `UnreadableDocument`, `ExtractionFailed`, `UnknownRoute`, `ReviewRejected`, `InvalidRecipient`, validation 422;
  `StaleGrid`, `AmbiguousDocumentNames`, `DocumentIdConflict`, `DeadlineIdConflict`, `DispatchBlocked` (with `blockers`) 409;
  `AnswerFailed` 502; `JobsUnavailable` 503 (ADR 0003); oversize upload 413 (`API_MAX_UPLOAD_BYTES`, default 25 MiB, see "Upload limit"); anything else 500 with a generic
  body and the traceback in the log only. A bare `ValueError` is deliberately not mapped: a corrupt stored row is a
  defect, not a client error. The table lives in `api/errors.py` and a test checks it covers every service error.
- **Review rows.** The service takes a DataFrame (UI-shaped); `review_rows` / `save_review_rows` wrap it so `api/`
  needs no pandas. A row that names an original (`_rid`) must carry every column and an unknown column is rejected: a
  missing or invented cell is never guessed. Cells are display text; the API never accepts a field status (the
  deterministic engine re-normalizes and marks edits `EDITED`).
- **Review concurrency (invariant review, fixed).** `_rid` is a position in the current record list, and the API is
  stateless, so a grid read earlier could be saved over records that have since been re-extracted, removed or reviewed
  by someone else, pairing the edits (and their audit events) with the wrong records. `POST /v1/review/grid` therefore
  returns a `version` (SHA-256 of the canonical JSON of the stored records, `review.grid_version`); `PUT /v1/review`
  requires it and answers 409 `stale_grid` when it no longer matches, with nothing written. The check and the write are
  two steps, not one transaction, so a change landing in that window is narrowed, not closed; closing it needs a
  compare-and-set in the repository (follow-up). Re-extraction does not take the version: it replaces the stored
  records, which is what makes older grids stale.
- **Upload limit (invariant review, fixed).** The multipart body is spooled before an endpoint runs, so the check in the
  endpoint alone does not cap what is received. `api/limits.py` adds a pure ASGI middleware on `POST /v1/documents`: a
  declared `Content-Length` above `API_MAX_UPLOAD_BYTES` plus 16 KiB of multipart overhead is refused with 413 before
  anything is parsed, and a body without `Content-Length` is counted as it arrives and cut off at the same cap. The
  endpoint then measures the real file part (the reported size, or the spooled stream's length when the parser reported
  none) and enforces `API_MAX_UPLOAD_BYTES` exactly; zero bytes is an unreadable document (422).
- **Accepted Phase 2 limits (invariant review, WARN, deliberately not fixed here):**
  - *Connection style.* `database.ensure_user` and `database.get_conversation_owner` open the connection with
    `get_db_connection()` and close it in `try/finally`, not with a context manager. It is always closed and matches the
    rest of the legacy `database.py`; both functions move into a tenant-scoped repository in `app/storage/` together with
    the users / conversations tables (ADR 0001 follow-up).
  - *Filename-keyed review rows.* The review grid shows `source_document` (a display name) and a hand-added row names its
    document by that name, resolved by `stored_ids_by_name`. Existing rows keep their `source_document_id` and the
    service never guesses one: a name shared by two documents is a 409 (`ambiguous_document_names`) and an unknown name
    is a 422. A `source_document_id` column in the grid is the clean fix but changes the UI-shared review contract
    (`records_to_dataframe` / `dataframe_to_records`), so it waits for the step that retires the DataFrame shape.
  - *`ensure_user` on a read.* `ActorCtx` registers the reviewer id as a user (idempotent `INSERT OR IGNORE`) also on
    `GET /v1/chat/conversations/{id}`, so that read writes one `users` row. It is harmless, and it goes away with the
    header-based identity when SSO / RBAC replaces `X-Reviewer-ID`.
- **Safe defaults.** `POST /v1/alerts/dispatch` is a dry run unless `dry_run=false` is passed together with a reviewer;
  a live send on blockers is 409 and sends nothing; an unconfigured channel is counted as simulated and never logged
  as `sent` (Principle 5, unchanged dispatcher).
- **Synchronous.** Upload, extraction and chat run inside the request (plain `def` endpoints, so the event loop is not
  blocked). Long-running work moves to jobs (202 + polling): done in ADR 0003 as additional endpoints under `/v1/jobs`,
  without changing the services or these synchronous endpoints.
- **Service additions (additive, behaviour of existing functions unchanged):** `ingestion.list_tenant_documents`,
  `ingestion.require_live_documents`, `identity.ensure_user` / `is_default_tenant`, `review.review_rows` /
  `save_review_rows` / `list_audit_events`, `chat.require_conversation`, `catalog.require_module`,
  `health.check_readiness`, `review.grid_version` and `errors.StaleGrid`; the storage conflict errors are re-exported from `app.services.errors`.
- **Dependencies (approved):** `fastapi`, `python-multipart`, `uvicorn` (runtime) and `httpx` (dev, `TestClient`), all
  pinned.

## Consequences
- The API is a few hundred lines with no business rule; the 630 earlier tests keep testing the unchanged domain.
- `app/services/` stays free of FastAPI, and `api/` free of repositories and SDKs (both enforced by tests).
- A multi-tenant cloud deployment cannot serve alerts, profile, chat or reports to a second tenant until those tables
  and the Chroma collections carry `tenant_id` (the follow-ups in ADR 0001). The single-company on-prem case is fully
  served by the default tenant.
- Header trust makes the API unsuitable for direct internet exposure until authentication exists.
- Known limits: no per-document locking (two concurrent extractions of one document: the last write wins) and the
  stale-grid check is not atomic with the save (see "Review concurrency"); embedding or
  index failures on upload are a generic 500 (the services let them propagate unchanged; the upload is rolled back);
  no chat history for a conversation of another reviewer, but a conversation id is otherwise a bearer secret.
- Invariants: tenancy (§5) is kept by gating the global stores rather than serving them; the field-status contract is
  pinned by a test (`FieldStatusName` equals `FieldStatus`); identity stays `document_id`; no new public signature
  changed.

## Alternatives considered
- Default scope "all live documents of the tenant": convenient, but it breaks the services' "never list everything"
  rule and makes a call's effect depend on hidden state.
- Serve the global stores to every tenant and document the leak: rejected, it mixes tenants' alert recipients, deadlines
  and company header.
- API key / bearer auth now: deferred to the SSO / RBAC step; a static key would not give per-user identity and would
  have to be replaced anyway.
- Map `ValueError` to 422: rejected, it hides defects and corrupt rows as client errors.
- Celery jobs in this step: deferred (done in ADR 0003); the services are synchronous and the adapter must not change their contract.

## Addendum (2026-12-04): the default-tenant gate is gone
The "Installation-wide stores" decision is superseded by ADR 0007: alerts, company profile, chat and report exports
are open to every tenant, each on its own rows; 403 `tenant_not_supported` no longer exists. The trust model above
is unchanged, so this widens what an unauthenticated caller can do (ADR 0007, Consequences).

## Addendum (2026-12-04): authentication
The trust model is superseded by ADR 0009: by default every `/v1` call needs a verified bearer token. Trusting
`X-Tenant-ID` / `X-Reviewer-ID` is now the explicit `AUTH_MODE=headers`, refused when `DATABASE_URL` is set.

## Addendum (2026-12-08): review concurrency closed
The version check, the `_rid` pairing and the write now rest on one read, and the write is a compare-and-set
(ADR 0011). A change in between answers 409 `stale_grid`; so can `POST /v1/deadlines/sync` when records keep changing.
