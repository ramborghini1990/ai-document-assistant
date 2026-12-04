# ADR 0008: tenant-scoped vector index in PostgreSQL (`pgvector`)

- Date: 2026-12-04
- Status: accepted (plan and the new image approved 2026-12-04)

## Context
Every relational table is tenant-scoped (ADR 0007), but the vectors stayed in one Chroma collection without a tenant,
against ADR-012. PostgreSQL installs also ran a second stateful service for them, and a failed delete or query there
was only logged (ADR 0006, consequences).

## Decision
- `DATABASE_URL` selects the index (`bootstrap.build_vector_index`): unset keeps Chroma (local folder or
  `CHROMA_SERVER_URL`); set uses `pgvector` in that database. `CHROMA_SERVER_URL` is then ignored and a warning logged.
  Nothing falls back from one to the other.
- Table `document_chunks` (PostgreSQL only): `tenant_id`, `document_id`, `embedding_model`, `chunk_index`,
  `page_number`, `text_utf8` (`BYTEA`, because page text can contain NUL), `embedding vector`; primary key
  `(document_id, embedding_model, chunk_index)`; foreign key `(tenant_id, document_id)` to `documents`.
- `app/storage/pg_vectors.py` (`PostgresChunkStore`) holds the SQL and receives vectors ready made;
  `app/services/adapters.py` (`PgVectorIndex`) embeds the query behind the `VectorIndex` port. All four port methods
  take an optional `tenant_id`.
- `embedding_model` is the collection: search, count and the indexed check are per model, and one model holds one
  dimension per tenant (`EmbeddingDimensionMismatch`; the check runs under a transaction-level advisory lock on
  tenant and model). The column has no fixed dimension.
- Exact cosine search (`<=>`), no approximate index. A search is always restricted to a tenant and a list of document
  ids, and HNSW / IVFFlat accept at most 2000 dimensions of the `vector` type while `gemini-embedding-001` returns 3072.
- A live document of the scope without vectors of the configured model refuses the whole search
  (`DocumentsNotIndexed`, before the query is embedded): an answer from the other documents would look complete.
- Removal deletes the chunks by id, and `mark_removed` deletes them again in its own transaction. A failed delete or
  query raises.
- Vectors travel as text with a `::vector` cast: no new Python package. The extension is created by
  `ensure_postgres_tables()`; the Compose database image is `pgvector/pgvector:pg16` and the `chroma` service is gone.
- Chroma mode validates `tenant_id` and does not store it (user decision, 2026-12-04): SQLite installs are
  single-company, and stamping a tenant would hide every chunk written before.

## Consequences
- One stateful store less in the stack; vectors are backed up, scoped and removed with the data they belong to.
- Every PostgreSQL server used by the app, the migration CLI or `TEST_DATABASE_URL` needs `pgvector`, and the role needs
  the right to create the extension unless an administrator did it. Without it the whole schema setup fails.
- **Existing documents have no vectors** after switching (migrated from SQLite, or indexed in Chroma): they must be
  uploaded again. Re-indexing from `document_pages` (it costs embedding calls) is not scheduled, see the addendum.
  Changing `GEMINI_EMBEDDING_MODEL` has the same effect; changing the output size of the same model is refused.
- `document_chunks` is the one table outside "additive in both schemas and in the migration": SQLite has no source for
  it (a test pins that it is the only one).
- Search cost grows linearly with the chunks of the documents asked about.
- Worker concurrency stays 1: raising it was not examined.
- The Chroma tenancy gap remains for SQLite installs.
- Reusing a `postgres:16` volume under the new image changes the operating system under the database: see Verification.
- Invariants: no field status, calculation, schema or frozen public signature changes.

## Verification
- Offline (part of `python check_health.py`): `tests/test_storage_pg_vectors.py`, `tests/test_storage_pg_schema.py`,
  `tests/services/test_service_pgvector_adapter.py`, `tests/storage_contract/test_contract_vectors.py` (Chroma leg),
  `tests/test_deploy_files.py`.
- Live (opt-in), executed on 2026-12-04 against `pgvector/pgvector:pg16` (PostgreSQL 16.15, pgvector 0.8.7): the
  contract suite with `test_live_pgvector.py` and both PostgreSQL legs, 657 passed.

```
docker run --rm -d --name doc-pg-test -e POSTGRES_PASSWORD=contract -e POSTGRES_DB=contract -p 127.0.0.1:55432:5432 pgvector/pgvector:pg16
set TEST_DATABASE_URL=postgresql://postgres:contract@127.0.0.1:55432/contract
python -m pytest tests/storage_contract -q -p no:cacheprovider
docker stop doc-pg-test
```

- Compose smoke test on 2026-12-04, fresh volumes, a one-page synthetic PDF and a real model key: five services healthy;
  ingestion through Redis and the worker stored one 3072-dimension chunk; the API answered a question from it; another
  tenant got 404 for read, delete and question; the UI script ran without errors in its container; the chunk survived
  `down` / `up`; deleting the document removed it.
- Volume reuse, 2026-12-04: a database created by `postgres:16` (16.16, Debian 13, collation 2.41) starts under
  `pgvector/pgvector:pg16` (16.15, Debian 12, collation 2.36) and keeps its rows, but logs a *collation version
  mismatch*; `REINDEX DATABASE` followed by `ALTER DATABASE ... REFRESH COLLATION VERSION` clears it. Tried on a
  three-row table only, not on a real stack. The tag `pgvector/pgvector:pg16-trixie` exists and would likely avoid the
  change; it was not tried.
- Not covered: a managed server, a role without the right to create extensions, load and search latency.

## Alternatives considered
- Tenant metadata in Chroma: keeps the second service and a store without constraints.
- A fixed `vector(3072)` column: ties the schema to one model, and a local model (Phase 3) has another size.
- An HNSW index on a `halfvec` cast: filtered approximate search can miss rows, for no measured gain yet.
- The `pgvector` Python package: a dependency for what a cast does.
- Answering from the indexed documents only: silently incomplete.

## Addendum (2026-12-04): no local cut-over or re-indexing
- The rows in the local `assistant.db` (old test documents, `extracted_records`, `document_meta`) are demo and test
  data from company presentations (user decision). They are not migrated or re-indexed, and a fresh PostgreSQL
  deployment starts clean.
- This closes the re-indexing follow-up, including the condition in ADR 0005 (addendum on vectors) that it be done
  before a real cut-over, and the local cut-over itself. The two legacy tables stay outside the migration.
- There is still no re-indexing command. Before moving an install whose data must be kept, or changing the embedding
  model on one, decide again between building it and uploading the documents again. The ADR 0007 upgrade and a real
  (not dry-run) migration have not been run on a user database.
- Next Phase 2 priorities: authentication / RBAC, and tenant-aware Row-Level Security / concurrency. Each needs its own
  plan and ADR.
