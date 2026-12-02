# app/services — local rules

Loaded when Claude reads or edits files in this folder. Use-cases only: the UI, the API and the workers call these
functions, and nothing above this layer touches a repository, the vector index or a model.

- Every function takes a `ServiceContext` first (`context.py`) and plain values after it. Never a Streamlit object,
  never `st.session_state`, never a global. Results are frozen dataclasses (`results.py`) or domain models.
- Failures are typed exceptions from `errors.py` (or the storage errors). Never `st.*`, never a sentinel string.
- Imports: stdlib, `app.domain`, `app.storage`, `app.extraction`, `app.alerts`, `app.reporting`, `app.rag` (pure
  helpers only) and `app.services`. Never `streamlit`, `fastapi`, `app.ui`, or a model SDK. `adapters.py` (and the
  composition root `bootstrap.py`) are the only modules that reach the legacy model / vector / SQLite helpers; a test
  enforces this.
- Scope is always explicit: a service gets the `document_ids` of the workspace and never lists "everything".
  An empty id list means nothing. Documents are keyed by `document_id`; names are display only.
- Tenancy: every repository call passes `tenant_id=ctx.tenant_id`.
- Store and return: a service never changes a field status, and a derivation never overwrites EXTRACTED / EDITED.
  A record without `source_document_id` is rejected, never stamped by guess.
- Review saves write the audit events first, then the result (a crash may over-report an edit, never lose one).
- Worker threads call only `extract_fn`; every repository write happens on the calling thread.
- Still global (no tenant): the alert recipients, the company profile, conversations, and the dispatcher's read of the
  deadlines. They are wrapped here unchanged until their storage step.
- Tests live in `tests/services/` and use fakes plus the `isolated_database` fixture.
