# ADR 0021: Per-tenant monthly quota of model operations

- Date: 2026-12-11
- Status: accepted (2026-12-11; plan approved by the user with the decisions below; implemented, not committed)

## Context
Every tenant shares one set of Gemini keys, and nothing limited what one tenant could spend. There was no quota, plan or
subscription model, and no accounting of model use at all (`grep` for quota / usage / subscription found only the HTTP rate
limits of ADR 0019, which bound the *rate* of requests per process, not the amount of model work per tenant and month).

Where the model is called today (`CLAUDE.md` §3: the legacy modules, reached through ports):

| Operation | Port and caller | Provider code |
|---|---|---|
| Structured extraction of one (document, schema) | `ctx.extract_fn`, run by `run_batch_extraction` in worker threads (`app/services/extraction.py`) | `app/ai/gemini.py` `generate_structured_json` (up to 4 attempts x every key) |
| Embedding of a document's chunks | `ctx.embedder.embed`, one request per sub-batch (`app/services/embedding_batches.py`) | `app/rag/embeddings.py` |
| A chat answer | `ctx.answers.answer` (`app/services/chat.py`), after `ctx.index.retrieve` embeds the question | `app/ai/gemini.py` `generate_answer` |
| OCR of a scanned page | inside `ctx.loader.load` (`app/rag/loader.py`) | `app/ai/gemini.py` `transcribe_image_with_vision` |

The invariants at risk: several processes (API, workers, the scheduled run) write the same counter (`app/services/CLAUDE.md`,
ADR 0011); worker threads may call only `extract_fn`; the provider rotates keys and retries inside one operation, and a
failure must not cost the tenant; a limit must never turn into an unmetered fallback.

The user approved the plan on 2026-12-11 with these decisions: limits come from environment variables; OCR inside the loader and
the embedding of a chat question are not metered separately; operations are metered, not tokens; a failed operation is refunded to
the month it was reserved in.

## Decision

### 1. What is counted
A tenant has, per calendar month (`YYYY-MM`, from `ctx.today()`), one counter per **kind** (`app/domain/quota.py` `QuotaKind`):

| Kind | One unit is | Taken |
|---|---|---|
| `extraction` | one (document, schema) extraction | for the whole batch, on the calling thread, before the first model call |
| `embedding` | one embedding request (a sub-batch of chunks) | before each request |
| `answer` | one chat answer, with the embedding of its question | before retrieval |

A unit is a *delivered operation*, not a provider HTTP request: key rotation and the retries inside `generate_structured_json`
are one unit. Tokens are not counted: the legacy functions return text only, and returning usage would change public signatures
(`CLAUDE.md` §5).

### 2. Limits
`get_model_quota_limits()` (`app/config.py`), read on every call: `MODEL_QUOTA_EXTRACTION_MONTHLY`, `MODEL_QUOTA_EMBEDDING_MONTHLY`,
`MODEL_QUOTA_ANSWER_MONTHLY` (a whole number of at least 0; `0` allows nothing; unset is unlimited) and `MODEL_QUOTA_TENANT_OVERRIDES`,
a JSON object `{"<tenant id>": {"<kind>": <limit or null>}}` that replaces the default for that tenant and kind (`null` lifts it). A blank
value, a bad number, malformed JSON, an unknown kind or a bad limit is a configuration error that stops the call: a mistake never
becomes "unlimited". With nothing set the platform behaves as before, and the counters are still kept. Changing a limit needs a restart
of the processes that read it; there is no plan table and no admin endpoint (that would be a new permission: ask first).

### 3. One atomic step, in storage
`ModelUsageRepository` (`app/storage/protocols.py`, `sqlite_usage.py`, `pg_usage.py`) over the table `model_usage (tenant_id, period, kind,
used)`, key `(tenant_id, period, kind)`, `used >= 0`.
- `reserve(period, kind, units, *, limit, tenant_id)` is one conditional upsert: `INSERT ... ON CONFLICT DO UPDATE SET used = used + n
  WHERE used + n <= limit`. SQLite takes its write lock for the statement; PostgreSQL's `ON CONFLICT DO UPDATE` locks the conflicting row
  and evaluates the `WHERE` on its latest version, so concurrent reservations queue on the row. A first insert larger than the limit is
  refused in Python (a fresh row has nothing for the `WHERE` to check). No separate "read, then write".
- `release(...)` subtracts and floors at zero, and never creates a row; `used(...)` reads.
- Kinds are opaque strings in storage. Every method takes `tenant_id`; the table has forced row-level security (`pg_schema._PROTECTED`), is
  in the migration `TABLES`, in the privacy `INVENTORY` (counters only, nothing personal), in `deploy/postgres/10-app-role.sh`, and is added
  additively to both schemas.

### 4. Service rules (`app/services/quota.py`)
- `reserve` raises `QuotaExceeded` (a `ServiceError`; API `429 quota_exceeded`, job code `quota_exceeded`) before the model is called.
- `metered(ctx, kind)` reserves, and gives the whole reservation back when the block raises. `refund` returns units **to the period of the
  reservation**, so a refund after midnight of the last day still lands in the right month. A refund that cannot be written is logged
  (`quota_refund_failed`) and never hides the original failure; the counter stays over-counted, the safe side.
- Embedding: the whole plan of sub-batches is checked once (`require_available`) so an ingestion that cannot fit stops before the first
  request; each request is then metered on its own, so a rate-limit retry or a batch split for size counts only the requests that were
  answered. A limit reached halfway by another process stops the ingestion with `QuotaExceeded`: what was delivered stays counted and
  nothing is stored (the chunks are indexed only after the last request).
- Chat: the unit is reserved after the request is validated (blank question, unknown conversation, no documents) and before retrieval; any
  failure of retrieval, prompt or model gives it back, and `QuotaExceeded` is not wrapped into `AnswerFailed`.
- Extraction: `_metered_batch` reserves `len(tasks)` on the calling thread, refuses a batch that does not fit as a whole (nothing runs,
  nothing is saved), gives back each task that ended in an error, and the whole batch when the run itself raises. A result that was
  delivered stays counted even if saving it fails: the model did the work.
- Nothing falls back: no other key, model or tenant is tried when a limit refuses.

### 5. Presentation
`QuotaExceeded` is in `api/errors.py` `SERVICE_ERRORS` (429, no `Retry-After`: the allowance returns next month, not in N seconds) and in
`jobs.ERROR_CODES` (tests keep the two tables equal). The Streamlit pages show it as a message (`tests/test_ui_quota.py`).

## Consequences
- A tenant can no longer spend more than its allowance, even across the API, several workers and the scheduler; a limit refuses before
  any model call, so a refusal costs nothing.
- Failures are free for the tenant, at the price of two known inaccuracies: a failure *after* the model answered (for example invalid JSON)
  is refunded although the provider billed it, so repeated bad documents under-count (bounded by the rate limits and job concurrency); and a
  process killed between a reservation and its refund over-counts (the safe direction). An extraction task whose document has no pages is
  counted although no model call is made.
- Not metered: **OCR of scanned pages** (inside the loader, one vision call per scanned page, invisible to the service layer) and the
  embedding of a chat question as a separate unit (it is part of the `answer` unit). Tokens are not metered.
- Limits are per installation configuration, not per subscription: changing one needs a restart.
- `Repositories` has a new member, `usage`; every code that builds one by name gets it from the factories.
- Invariants kept: tenant isolation (every call carries `tenant_id`, forced RLS), worker threads call only `extract_fn`, no model SDK import
  outside `app/ai` and `app/rag`, no public signature changed, `assistant.db` untouched by tests, additive schema only. Unverified: the
  PostgreSQL statements (`pg_usage.py`, the table, its policy) were checked offline only (statement shape, tenant binding, schema, migration
  plan); `tests/storage_contract/test_contract_usage.py` and the tenancy contract will run them on a `pgvector/pgvector:pg16` server with
  `TEST_DATABASE_URL`, which was not available for this change.

## Follow-ups
1. **Meter OCR first.** Vision calls are the most expensive operation per unit and are the one thing a tenant can still spend without
   limit: a scanned PDF is one vision call per page. Needs the loader to report the pages it sent to the vision model (a field on the page
   dicts, or a counter passed through the `DocumentLoader` port) so `ingest_document` can reserve a `vision` kind before the call, and a
   refund policy for pages that fail. It adds a `QuotaKind` and its variable; nothing in storage changes.
2. Count tokens when the provider layer of Phase 3 (`app/ai/providers/`) returns usage with the text.
3. A read endpoint and a UI line for "used / limit this month" (a new permission, ask first).
4. Limits in a table with an admin endpoint instead of the environment.

## Alternatives considered
- In-memory counters like the HTTP rate limits (ADR 0019): wrong with several processes and lost on restart.
- Counting provider HTTP requests: would charge tenants for key rotation and provider retries, and needs the legacy provider code changed.
- Check, then write: two processes can both pass the check; the limit would be a hint.
- Metering inside the worker threads or the adapters: the threads may not touch repositories, and the adapters have no tenant.
- Charging every attempt, failed or not: punishes tenants for provider outages; refunded instead (the user's decision).
- Partial batches when only some of an extraction batch fits: would have to invent which documents to skip; all or nothing instead.
