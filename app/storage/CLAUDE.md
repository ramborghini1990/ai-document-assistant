# app/storage — local rules

Loaded when Claude reads or edits files in this folder.

- Repositories are the only place SQL for documents, pages, extraction results, review events, deadlines and
  background jobs lives. Protocols are in `protocols.py`; SQLite implementations are `sqlite_*.py`; `factory.py` assembles them.
- Imports: stdlib, `app.config`, `app.domain` and `app.storage` only (a test enforces it). Never `streamlit`,
  `fastapi`, a model SDK, `app.extraction`, `app.alerts` or `app.ui`. No schema, module or field name in a string
  literal: they are opaque values here, and validating them against the registry is the service's job.
- Every public method takes keyword-only `tenant_id: Optional[str] = None` (ADR-012). `None` resolves to the
  configured default tenant; a blank value raises. A row of another tenant is "not found" and is never
  overwritten (`NotFound`, `DocumentIdConflict`, `DeadlineIdConflict`). A test checks this on every method.
- Identity is `document_id`. `filename` / `source_document` are display names and never a lookup key. An empty
  id scope means "nothing", never "everything".
- SQL: scoped connections from `connection.py` only (resolves `get_db_path()` per call, foreign keys on,
  commit / rollback / close), `?` parameters for every value, UUID ids, ISO dates, UTC ISO timestamps with an
  offset from an injectable `Clock`. Validate all input before opening the transaction.
- Store and return, never compute: no recalculation, no status change, no repair. Reads are strict (`from_dict`)
  and raise `ValueError` naming the row and key. `review_events` is append-only (triggers); do not add an update
  or delete method for it.
- `jobs` (ADR 0003): every state change is one conditional `UPDATE` that returns `False` when it does not apply
  (wrong status, unknown id, another tenant), and a terminal job never changes. Kinds and codes are opaque strings here;
  only the status is checked (`app.domain.jobs.JobStatus`). Params and results are JSON objects, never bytes.
- New table or column: additive only, in `schema.py` (`ensure_storage_tables`), with a test in
  `tests/test_storage_schema.py`. Tests use the `isolated_database` fixture, never `assistant.db`.
