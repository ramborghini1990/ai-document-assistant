# app/services — local rules

Loaded when Claude reads or edits files in this folder. Use-cases only: the UI, the API and the workers call these
functions, and nothing above this layer touches a repository, the vector index or a model.

- Every function takes a `ServiceContext` first (`context.py`) and plain values after it. Never a Streamlit object,
  never `st.session_state`, never a global. Results are frozen dataclasses (`results.py`) or domain models.
- Failures are typed exceptions from `errors.py` (or the storage errors). Never `st.*`, never a sentinel string.
- Imports: stdlib, `app.domain`, `app.auth`, `app.storage`, `app.extraction`, `app.alerts`, `app.reporting`, `app.rag`
  (pure helpers only) and `app.services`. Never `streamlit`, `fastapi`, `app.ui`, or a model SDK. `adapters.py` (and the
  composition root `bootstrap.py`) are the only modules that reach the legacy model / vector / SQLite helpers; a test
  enforces this.
- Scope is always explicit: a service gets the `document_ids` of the workspace and never lists "everything".
  An empty id list means nothing. Documents are keyed by `document_id`; names are display only.
- Tenancy: every repository and vector-index call passes `tenant_id=ctx.tenant_id`. The index is Chroma without
  `DATABASE_URL` and `pgvector` with it (`bootstrap.build_vector_index`, ADR 0008); only the latter isolates tenants.
  It refuses a search that includes a live document without vectors: never answer from the rest.
- Retrieval (ADR 0017): `index.retrieve` is hybrid by default (`RAG_RETRIEVAL_MODE`, `RAG_RRF_K`, `RAG_HYBRID_POOL`): the
  dense search fused with BM25 over the text of the same documents, so an exact code, article or protocol number is not
  missed. The port, the result keys and `distance` are unchanged; `dense` is the old behaviour. A failing lexical leg raises,
  it never falls back to dense. The scoring lives in `app/rag/hybrid.py` (pure) and is orchestrated only in `adapters.py`; a
  service never scores or ranks chunks itself.
- Store and return: a service never changes a field status, and a derivation never overwrites EXTRACTED / EDITED.
  A record without `source_document_id` is rejected, never stamped by guess.
- Other processes write the same documents (ADR 0011). A write that depends on what was read is one compare-and-set:
  `extractions.replace_results` (results with their audit events) and `deadlines.sync_documents`, with the read of
  `extraction.read_results` as `expected`. Never read, then `save_result` / `record_edits` / `upsert` separately. On
  `ResultConflict`: a review answers `StaleGrid`; re-extraction and deadline sync rebuild and retry, without calling the
  model again.
- Worker threads call only `extract_fn`; every repository write happens on the calling thread.
- Alerts (ADR 0007): deadlines, recipients, the delivery outbox and the alert log of one dispatch all come from
  `ctx.repos` in `ctx.tenant_id`; never mix tenants. SMTP / Twilio settings are installation-wide. A conversation is "not
  found" for another tenant or user.
- Alert delivery (ADR 0012): a real send is preceded by `outbox.claim` and followed by `outbox.finish`; never read "was
  it sent" and then send. A claim without an outcome becomes `unknown` and is never sent again. `ctx.tenants` is read only
  by `alerts.dispatch_all_tenants`, which the CLI and the worker task call; never an API route or the UI (a test pins
  the callers).
- Jobs (ADR 0003, `jobs.py`): a `submit_*` validates everything (queue, reviewer, live documents, route) before it creates
  the row, stages the bytes and enqueues; a refused request leaves no row and no staged file, but a staging or enqueue
  failure after the row exists leaves a `failed` row (`staging_failed`, propagated as a 500; `queue_unavailable`, a 503)
  and removes the staged file. `run_job` claims with a
  compare-and-set, runs the existing service unchanged in the tenant and as the requester stored in the row, and records
  the outcome: known service errors keep their code, anything else is `internal_error` with a generic message. No automatic
  retry (ingestion is not idempotent). Queues (`job_queues.py`) and `staging.py` are stdlib only; Celery lives in `worker/`.
- Authentication (ADR 0009, 0013, `auth.py`): builds the authenticators from `AUTH_*` and checks permissions. Services
  do not check roles themselves; the API does, per route, and the UI, per action. Both bind the caller with
  `ServiceContext.for_principal`. A new UI action needs its permission check and a row in
  `tests/services/test_service_ui_roles.py`.
- KPI trend (ADR 0014, `dashboard.py`): compare only with a stored snapshot of the previous month; never rebuild or
  estimate the past. A run whose `today` is not the real date records no snapshot.
- Tests live in `tests/services/` and use fakes plus the `isolated_database` fixture.
- Model quota (ADR 0021, `quota.py`): per tenant, calendar month and `QuotaKind`, counted in delivered operations (never provider
  requests, never tokens). Reserve before the model is called, on the calling thread, never in a worker thread: `metered(ctx, kind)`
  (gives the reservation back when the block raises) or `reserve` / `refund` (a partial refund of a batch). `refund` goes to the period of the
  reservation, never raises, and never hides the failure behind it. `QuotaExceeded` is not wrapped into another error (`chat.answer_question`
  lets it through). A new model call in a service needs a unit of an existing kind, or a new `QuotaKind` with its `MODEL_QUOTA_*_MONTHLY`
  variable (config reader, ADR, test). Not metered: OCR inside the loader (first follow-up in the ADR). Tests: `tests/services/test_service_quota.py`.
- Personal data (ADR 0020, `privacy.py`): `export_subject`, `erase_subject`, `search_candidates` and `mask_reviewers`. A subject is named
  exactly (a user id, or a recipient channel and address); a string found in free text is only reported (places, never text, scope
  explicit, at least `MIN_SEARCH_CHARS`) and is never erased by match. The pseudonym is `app.domain.privacy.subject_alias` with
  `get_erasure_key()`; no key is `ErasureNotConfigured` before anything is read or changed, and the key never appears in a message or a
  log (logs hold kind, alias and counts, never the subject). `review.list_audit_events` is the one reader of `review_events` and passes it
  through `mask_reviewers`: stored rows never change, and once a tenant has erased a user a missing key fails the read instead of showing
  the id. The adapter checks `Permission.PRIVACY_MANAGE`; this layer does not.
