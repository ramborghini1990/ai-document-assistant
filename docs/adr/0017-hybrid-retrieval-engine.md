# ADR 0017: hybrid retrieval engine (BM25 lexical search + dense vector search, fused with RRF)

- Date: 2026-12-09
- Status: accepted (plan and the four open choices approved 2026-12-09)

## Context
Chat retrieval was a dense search alone: the question is embedded and the nearest chunks by cosine distance are returned
(`PgVectorIndex.retrieve`, `retrieve_relevant_chunks`). An embedding captures meaning, not spelling. A question that
names `16.01.04*`, `D.Lgs. 152/06`, `Art. 183` or a protocol number `1234/2024` can have its exact chunk ranked below
paragraphs that only talk about waste, and with `RAG_TOP_K = 4` it is then simply absent from the prompt. The domain is
full of such identifiers (EER waste codes, statutory references, protocol numbers), and a wrong or missing citation is the
failure the platform exists to avoid.

A model is not the fix: ranking by keyword is deterministic text matching and belongs in pure Python (Principle 1).

## Decision
**Engine (`app/rag/hybrid.py`, stdlib only, no clock, no database, no model).**
- *Terms.* A text yields its words (case and accent folded), the adjacent pairs that contain a number (`art 183`, `152 06`)
  and the *identifiers* it holds. Identifiers are recognised by shape, never by a word list (Principle 3): a code of three
  groups of two digits with the trailing `*` kept (`16.01.04`, `16 01 04`, `160104`, `16-01-04` are one code; `16.01.04*`
  is another, as in the waste catalogue the star marks a hazardous entry), a number and a year around a slash written
  exactly (`152/06` is never expanded to `152/2006`: that would be a guess), and a short word, a dot and a number
  (`Art. 183`, `n. 1234`). Numbers are whole tokens, so `183` never matches `1830`.
- *BM25* (`k1 = 1.2`, `b = 0.75`, `idf = ln(1 + (N - df + 0.5) / (df + 0.5))`) over the chunks of the scope. `LexicalScorer`
  is streaming: the caller feeds every chunk once, in any order, and only the term counts of the chunks that match are kept,
  never their text. Equal scores break by `(document_id, chunk_index)`, so the result is reproducible.
- *Exact identifiers rank first.* A hit that holds more of the question's identifiers ranks before a hit with a higher BM25
  score. A short word and a number count as an identifier in the question only when the question writes the dot
  (`Art. 183`); without it (`il 15`, `art 183`) they are ordinary words and still score.
- *Reciprocal Rank Fusion* (`score = sum 1 / (k + rank)`, `k = RAG_RRF_K`, default 60) of the dense and the lexical lists, each
  with a pool of `max(RAG_HYBRID_POOL, 2 * top_k)` candidates (default 20).
- *Anchor floor.* The best `max(1, top_k // 2)` chunks that hold an exact identifier of the question are always kept, whatever
  the dense search thought of them; the other places go to the fused order. Dense results are never all displaced. When
  more chunks hold the identifier than the floor allows, the rest compete by their fused score: all of them are **not**
  guaranteed.
- With no lexical match the dense order is returned exactly as it was.

**Storage (PostgreSQL, `app/storage/pg_vectors.py`).** Two methods, both inside `tenant_session`, both filtered by tenant,
embedding model, live document and the id scope (ADR 0008, 0010): `scan_text` returns a page of `ChunkText` (no vector)
ordered and paged by the key `(document_id, chunk_index)`, and `fetch_matches` returns the chunks with exactly the given
keys with their real cosine distance. Storage returns text and never scores it (it may not import `app.rag`). No schema,
index or migration change; `search` is unchanged.

**Adapters.**
- `PgVectorIndex.retrieve` (`app/services/adapters.py`): the `DocumentsNotIndexed` check first, one query embedding, the
  dense search with the pool, the lexical scan in pages of `SCAN_PAGE_SIZE` (500), `fuse`, and one `fetch_matches` for the
  winners the dense search did not return. A chunk deleted between the scan and the fetch is left out; nothing is invented.
- `retrieve_relevant_chunks` (`app/rag/retriever.py`, used by `ChromaVectorIndex`): the same, with `collection.get` pages
  for the lexical leg and, for a winner found only by the text, its embedding read back from Chroma and a cosine distance
  computed for at most `top_k` vectors. It gains one optional keyword, `mode`. A legacy chunk without `document_id` or
  `chunk_index` is identified by its Chroma id and gets no invented identity in the result.
- `VectorIndex.retrieve`, the result dict and its keys are unchanged: a lexical-only winner carries its real distance, so no
  consumer sees a new shape.

**Configuration** (read on every call, `get_rag_retrieval_settings`): `RAG_RETRIEVAL_MODE` = `hybrid` (default) or `dense`
(the vector search alone, with the call sequence of before this ADR); `RAG_RRF_K` (60); `RAG_HYBRID_POOL` (20). An unknown
mode or a number below 1 is a configuration error, never a fallback.

**Failures.** The lexical leg and the fetch raise (a search that silently lost half of itself would look complete); on the
PostgreSQL path every storage error raises as before. The Chroma dense query keeps its old contract: a failing query is
logged and returns `[]` (ADR 0006, open follow-up), pinned by `tests/test_logging_behaviour.py`; in hybrid mode that
happens before the lexical leg, so the answer is the same empty one.

## Consequences
- A chunk that names the exact code, article or protocol number of the question reaches the prompt even when the embedding
  ranks it last. Verified on both backends with deliberately orthogonal vectors.
- **Cost.** Every hybrid question reads the text of every chunk of the scoped documents and tokenises it in Python: linear
  in the size of the scope, on top of the exact vector search (itself linear, ADR 0008). On a 300-page document (about 1200
  chunks) that is about 1.1 MB of text per question. No latency was measured here; a stored token column or `tsvector`
  (a derived, additive column that needs a backfill, and exists only on PostgreSQL) is deferred until a measured latency
  warrants it (user decision, 2026-12-09). `RAG_RETRIEVAL_MODE=dense` is the escape hatch.
- The scan pages are separate transactions: a document uploaded or removed during one question can be seen on one page and
  not on the other. It can skew the statistics of that single question; it cannot cross a tenant, and a chunk removed
  after the scan is dropped by `fetch_matches` instead of being returned.
- A chunk that shares only words with the question (the plain code `16.01.04` for a question about `16.01.04*`) can still be
  returned by BM25, ranked after the exact one and never given a reserved slot.
- Pre-0017 chunks need nothing: the lexical side reads the stored text and `chunk_index` that already exist.
- No field status, calculation, schema or frozen public signature changes; no dependency was added (no `rank_bm25`).
- Invariants: no model computes or ranks (P1); no UI change (P2); no schema name, field or keyword in code, shapes only (P3);
  PostgreSQL only through `pg_connection` and `tenant_session`, Chroma through its scoped client, no `assistant.db` in tests
  (P4); alerts untouched (P5); tests added and none removed (P6). Tenancy is on both new storage methods and RLS stays
  forced (no new table), identity stays `document_id`, the embedding model still separates collections.

## Verification
- Offline (part of `python check_health.py`), 2026-12-09, `ASSISTANT_DB_PATH` on a scratch file (the local `assistant.db` was
  byte-identical before and after): 2914 passed (was 2789), mypy strict clean on 116 files. New or extended:
  `tests/test_rag_hybrid.py` (engine), `test_rag_hybrid_config.py`, `test_rag_hybrid_retrieval.py` (Chroma path),
  `tests/test_storage_pg_vectors.py`, `tests/services/test_service_pgvector_adapter.py`,
  `tests/storage_contract/test_contract_vectors.py`.
- Live (opt-in), 2026-12-09, against `pgvector/pgvector:pg16` with the command of ADR 0008: the whole
  `tests/storage_contract` suite ran once and found three failures, all in the new tests (a wrong expectation about a live
  document whose chunks were removed, which PostgreSQL refuses with `DocumentsNotIndexed`, and five chunks given six
  vectors); no product code changed for them. After fixing the tests, `test_contract_vectors.py`, `test_live_pgvector.py`
  and `test_live_rls.py` were run again: 182 passed. The other contract files passed in the first run, which preceded the
  later pool cap and the explicit-`dense` change (neither touches storage). The suite was not run as one uninterrupted pass.
- Reviewer (`invariant-reviewer`): PASS, no blocking row. Its minor findings were fixed: the pool is capped at 1000 (the
  storage limit), an explicit `mode="dense"` no longer needs valid hybrid settings, and a doc pointer was corrected.
- Not covered: latency and memory on a large scope (no benchmark was run), a managed PostgreSQL server, and a real embedding
  model (all vectors in the tests are hand-made); the Chroma lexical scan pages by offset, so a write during one question
  can skip or repeat a chunk for that question only.

## Alternatives considered
- `tsvector` / `pg_trgm` full-text search in PostgreSQL: not available on Chroma installs, stems words (a code is not a word),
  needs a column or index plus a backfill for chunks already stored, and ranks differently on the two backends. Deferred,
  see Consequences.
- A stored token column: same backfill problem; deferred until latency is measured.
- Substring filters (`ILIKE '%16.01.04%'`) as the only lexical side: misses `16 01 04` and `160104`, has no ranking and no
  statistics.
- Identifier patterns in `schemas/*.json`: a new configuration file the registry and the "6 modules / 10 schemas" baseline
  do not know; the patterns are generic shapes, not domain names (user decision, 2026-12-09).
- All identifier-holding chunks take every slot: a question that names a common code would crowd out the semantic answer.
  The floor keeps half the slots for the fused order.
- Scoring in the storage layer: it may not import `app.rag` and must store and return, never compute.
- Falling back to dense-only when the lexical leg fails: silently incomplete.
- `rank_bm25` or Elasticsearch: a new dependency or service (CLAUDE.md §5).
