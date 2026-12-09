# ADR 0015: large-document RAG scaling (adaptive embedding batches, adjacent-chunk merging, a bounded prompt)

- Date: 2026-12-09
- Status: accepted (plan and the three open choices approved 2026-12-09)

## Context
Ingestion and chat were written for documents of a few pages.

- **Embedding.** `get_batch_embeddings` split at a fixed 90 texts (`app/rag/embeddings.py`, old line 41) with no limit on
  size, and `ingest_document` made one call and reported nothing between 0.35 and 0.85 of the progress. A rate limit on
  the last key raised a plain `RuntimeError`: the "all keys rate-limited" branch could not be reached for the last key, so
  one 429 lost the whole upload and the work already paid for. The number of vectors returned per request was never
  checked, so a short answer would have shifted every later vector by one chunk.
- **Chat.** Retrieval returns `RAG_TOP_K = 4` chunks, so the chunk text is small, but the structured context
  (`build_document_structured_context`) has one block per record and no bound, and four sources are too few for a
  300-page document. A source carried one page; two adjacent chunks were two sources.
- **Position was lost.** PostgreSQL stores `chunk_index` (`pg_vectors.py`) but `_as_chunk` dropped it, and Chroma stored
  none, so adjacent chunks could not be recognised without guessing from the text.
- Measured on a synthetic 300-page document of 3000 characters a page: 1200 chunks (899 characters each), 14 embedding
  calls at 90 texts, and about 120 MB of vectors (3072 dimensions as Python floats) held until the last batch is done.

## Decision
**Embedding (`app/services/embedding_batches.py`, `app/rag/batching.py`, `app/rag/errors.py`).**
- Chunks go in sub-batches planned from `EMBED_BATCH_MAX_ITEMS` (90) and `EMBED_BATCH_MAX_CHARS` (100000: 90 chunks of the
  default size still travel together). A text longer than the character limit is sent alone, never cut.
- The provider raises typed errors and never sleeps (`app/ai/CLAUDE.md`): `EmbeddingRateLimited` (with the wait the service
  asked for, or none) and `EmbeddingPayloadTooLarge` (HTTP 413, or a 400 whose message names a size or count limit; any
  other 400 stays a plain error). They subclass `RuntimeError`, so old handlers keep working, and they are renamed when
  `app/ai/providers/` exists. They live in stdlib-only `app/rag/errors.py` so a service can catch them without importing
  the SDK.
- The caller owns the policy. A batch refused for its size is split in two, down to one text; one text that is still
  refused fails the upload. A rate limit is waited out: for what the service asked, else 2, 4, 8 ... seconds (at most 60,
  no jitter, so it is testable), for `EMBED_RATE_LIMIT_ATTEMPTS` (5) tries. The total wait is at most
  `EMBED_RATE_LIMIT_MAX_WAIT_SECONDS` (300) and at most half of `job_stale_seconds`; a wait that does not fit is not
  started. Waits are slept in slices of 10 seconds and reported on each, so `update_progress` keeps the job heartbeat
  moving. Any other failure is not retried.
- What comes back is checked, not repaired: one vector per text, one dimension for the whole document.
- Vectors are held in memory until all batches are done, so ingestion stays all-or-nothing (nothing is written before the
  last vector exists). Progress is real: the stretch 0.35 - 0.85 of the upload follows the texts embedded. A document that
  fits one batch reports exactly the steps it always did.
- `ServiceContext.sleep` (default `time.sleep`) is the only clock the loop uses; tests inject a fake.

**Chunk position.** The chunker stamps `chunk_index` (the position among the chunks of the upload, with `document_id`);
Chroma stores it when present; `_as_chunk` exposes PostgreSQL's. It is the same number on both backends (a test compares
it with the position `prepare.chunks` assigns). No schema change and no migration. Chunks stored before this have none,
and they are never merged.

**Merging (`app/rag/context_merge.py`).** Chunks of one `document_id` with consecutive `chunk_index` become one passage,
in document order, capped in length. Only those two facts are used, never a file name, a page or the text. On one page
the chunker repeats `RAG_CHUNK_OVERLAP` characters: they are removed only when the end of one chunk and the start of the
next are exactly equal over at least half of it, otherwise both chunks are kept whole. Across pages nothing is repeated.
`Passage.pages` lists every page covered, and the prompt shows `Pages: 41-43`, so a citation is never lost by merging.

**Budget and pages (`build_rag_prompt`, `build_document_structured_context`, `chat.answer_question`).**
- `max_context_chars` bounds the document context (structured data + sources). The fixed instructions and the schema
  guidelines come on top. The unit is characters, not tokens: no tokenizer is a dependency, and the budget is an upper
  bound tuned to the model window.
- The structured data is cut by whole records, in order, to at most `RAG_STRUCTURED_SHARE_PERCENT` of the budget, and a note
  names the records left out by document and page. What it does not use goes to the sources.
- Sources are packed in rank order into context pages (`pack_pages`): never skipping one to fit a lower-ranked one,
  never cutting one. Page `context_page` (default 1) goes in the prompt, with a note that names, by document and exact
  pages, every source not on it, and tells the model not to infer their content. A source too long for the budget is
  listed in that note instead of overflowing. It is a single model call: no map-reduce over the pages.
- `get_rag_context_settings` refuses a configuration where the extracted data cannot get `RAG_STRUCTURED_MIN_CHARS` or
  the sources cannot hold one chunk, its header and the note, so a page is never empty and never overruns.
- `answer_question` takes the large-document path when the chunks of the workspace's documents exceed
  `RAG_LARGE_DOC_CHUNKS` (300): `RAG_LARGE_TOP_K` (12) sources, merged, within `RAG_CONTEXT_MAX_CHARS` (24000). Below it,
  nothing changes: the same `RAG_TOP_K`, the same prompt (a test pins its hash). A context page that does not exist
  raises `ContextPageOutOfRange` before any model call, and nothing is saved.

## Consequences
- A 100-page upload makes ceil(chunks / 90) calls and reports progress between them; a 429 is waited out instead of
  losing the upload; a short or mixed-dimension answer fails loudly. A 300-page question stays under the budget and still
  names every page it used or left out.
- Every question now counts the chunks of its documents first (one `count_chunks` per document), to pick the path.
- Documents indexed before this have no `chunk_index`: they are budgeted but not merged, until they are uploaded again.
  No re-indexing is done (the local `assistant.db` is demo data).
- The vectors of one document are in memory at once (about 120 MB for 300 pages), per concurrent ingestion job.
- A job whose embedding stays rate limited fails with the generic `internal_error` code (ADR 0003). No dedicated code is
  added here.
- The per-request limits of the Gemini embedding service were not verified from here: the defaults keep today's 90 items,
  and the split on a size refusal covers a lower real limit. The 400 size hints are matched on the message text; an
  unexpected wording becomes a plain error, never a guess.
- `app/rag/__init__.py` no longer imports `app.ai.prompts` at import time (it resolved on first use through a module
  `__getattr__`): it was an upward dependency and, with `prompts.py` importing `app.rag.context_merge`, a cycle.
- Invariants: no model computes or summarises anything (P1); no UI change (P2); no schema, field or keyword in code (P3);
  embedding happens before any transaction is open and the waits report progress (P4); alerts untouched (P5). The
  signatures of `build_rag_prompt` and `get_batch_embeddings` only gain optional keywords and keep their output by
  default (CLAUDE.md §5). Identity stays `document_id`, tenancy stays on every index call, and no dependency was added.
- `app/ai/CLAUDE.md` still describes `app/ai/providers/` and `ProviderRateLimited`, which do not exist yet: a doc to fix
  when Phase 3 starts.

## Alternatives considered
- Map-reduce over every context page (a model combines partial answers): another model-written step, and cost and
  rate-limit pressure multiplied by the number of pages. Rejected for one call and an explicit next page.
- Write each batch to the index as it is embedded: less memory, but partial chunks until a rollback, and a change of the
  order of writes. Rejected to keep ingestion all-or-nothing.
- Estimate the budget in tokens: a new dependency or an inexact ratio. A character budget is an honest upper bound.
- Merge by comparing the text of chunks, or by page and file name: a guess. Rejected for the stored position.
- Add a position column or a table in PostgreSQL: it already stores `chunk_index`; only the adapter dropped it.
- The large path always on, or behind an environment switch only: always on changes small workspaces for nothing; a
  switch leaves large documents on the old path by default.
- Sleep inside the provider call: forbidden by `app/ai/CLAUDE.md`, and untestable.
