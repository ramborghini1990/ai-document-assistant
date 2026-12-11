# CLAUDE.md — Document Intelligence & Compliance Platform

@AGENTS.md

> This file is the router. It stays under ~150 lines. Details live next to the code
> (`app/*/CLAUDE.md`, loaded when Claude works in that folder) and in `docs/adr/`.
> If a doc disagrees with the code or with `python check_health.py`, the code wins:
> say so and propose a doc fix instead of guessing.

## 1. State (update at every milestone via `/milestone`)
- Version v2.7. Phase 1 of 3 done. Baseline: `python check_health.py` → 6 modules / 10 schemas /
  1 fallback / 3595 tests green (8 `e2e` deselected) / mypy strict clean on 134 files (4 gate steps).
- Active phase: **Phase 2** (ADRs `0001`-`0022`). Done: service layer, FastAPI `/v1` with bearer tokens and roles
  (`AUTH_MODE`, default `jwt`; `headers` is SQLite only), jobs, PostgreSQL (`DATABASE_URL`, default SQLite) with
  migration, pool, tenant-scoped tables and `pgvector` (else Chroma), forced RLS (restricted role), Docker Compose, concurrent workers (2 jobs on PostgreSQL, 1 on SQLite), alert outbox and scheduled all-tenant alert run (`ALERT_DISPATCH_TIME`), UI sign-in and roles, monthly KPI trend, adaptive embedding batches and large-document RAG (bounded prompt, merged adjacent chunks), hierarchical child records (permit conditions with their own date and person, ADR 0016), hybrid retrieval (BM25 + dense, RRF; `RAG_RETRIEVAL_MODE`, ADR 0017), optional Caddy TLS overlay (`docker-compose.tls.yml`), backup and rehearsed restore for SQLite/Chroma and PostgreSQL (`python -m app.storage.backup_cli`), with authenticated AES-256-GCM encryption (`BACKUP_ENCRYPTION_KEY`), a scheduler entry point (`<store> run`), retention (`BACKUP_RETENTION_*`) and an optional rclone copy off the host (`BACKUP_OFFSITE_REMOTE`) (ADR 0022), per-IP and per-caller API rate limits (`API_RATE_LIMIT_*`) (ADR 0019), personal data export and erasure by pseudonymization (`/v1/privacy/*`, `Permission.PRIVACY_MANAGE`, required secret `ERASURE_KEY`, ADR 0020), per-tenant monthly quota of model operations (`MODEL_QUOTA_*`, table `model_usage`, `app/services/quota.py`, ADR 0021).
- Open: TLS only tried with Caddy's local CA, backups (ADR 0022): the key must be kept offline by the operator (lost key = no readable backup), no key rotation, the off-host copy ran only against a fake rclone, the host scheduler and the remote's lifecycle rule are the operator's, rate-limit counters in memory of one API process (no UI limit), tenant in Chroma (SQLite installs), OIDC redirect tried only with the trial Keycloak (ADR 0018; Entra ID / Auth0 / Okta untried; pilot gaps ranked in `docs/pilot-setup.md`), no command to requeue an `unknown` alert delivery, chunks indexed before ADR 0015 are not merged until uploaded again, hybrid lexical scan latency unmeasured, erasure leaves `review_events`, backups and logs untouched (DPO must confirm the Art. 17(3) basis), names in free text are reported never erased, the identity provider account is deleted separately, no tenant offboarding, OCR of scanned pages is not metered by the model quota (first follow-up of ADR 0021; no tokens, limits come from the environment and need a restart, no usage endpoint, PostgreSQL legs of the quota tests not run on a live server).
  The local `assistant.db` is demo data (2026-12-04): no cut-over or re-indexing; PostgreSQL starts clean.
- Phase names: "Phase 2" = FastAPI + jobs + Postgres. "Phase 3" = on-prem local models.
  `docs/archive/INSTRUCTIONS.md` uses an older, unrelated PHASE 0–13 numbering: never read phase numbers from it.

## 2. Commands
- Full gate (must exit 0 before any task is done): `python check_health.py`
- Fast suite: `python -m pytest -q -p no:cacheprovider`
- Real PostgreSQL contract leg (opt-in): set `TEST_DATABASE_URL` (a `pgvector/pgvector:pg16` server), run
  `python -m pytest tests/storage_contract -q`.
- SQLite → PostgreSQL cut-over: `python -m app.storage.migrate --dry-run`, then without the flag (procedure: ADR 0005).
- One file: `python -m pytest tests/test_pipeline.py -q -p no:cacheprovider`
- End-to-end smoke test of a RUNNING stack (opt-in, never in the gate; setup: `docs/pilot-setup.md`):
  `E2E_API_URL=... python -m pytest tests/e2e/test_pilot_smoke.py -m e2e -p no:cacheprovider -s`.
- Setup: `pip install -r requirements-dev.txt` (runtime pins live in `requirements.txt`; tools in the dev file).
- Lint/types: `ruff check app tests` (minimal rule set, 41 legacy findings pending) · `mypy` (strict; targets from
  `pyproject.toml`; enforced as step 4/4 of `check_health.py`).
- Logging: no `print(` in `app/`; use `logging.getLogger(__name__)`. Entry points call `configure_logging()`
  (`app/logging_config.py`, level from `LOG_LEVEL`). The alerts CLI output now goes to stderr via logging.
- App: `streamlit run app/ui/streamlit_app.py` · Alerts CLI: `python -m app.alerts.run --dry-run`
- Root-level `test_*.py` hit the live Gemini API. They are not the suite. Never add tests there.

## 3. Layers (dependencies point DOWN only)
```
app/ui/  api/  worker/          presentation & transport  → may import services only
app/services/                   use-cases                 → domain + storage + providers
app/extraction/ app/alerts/ app/reporting/ app/rag/      domain (pure)
app/domain/                     typed models (frozen dataclasses, stdlib only, import nothing from app/)
app/storage/                    repositories (SQLite default, PostgreSQL via DATABASE_URL)
app/auth/                       bearer token verification (the ONLY place `jwt` is imported)
app/ai/providers/               model access: PLANNED (Phase 3), does not exist yet. Target rule: the ONLY place a
                                model SDK/HTTP client is imported. Today `app/ai/gemini.py` and `app/rag/embeddings.py`
                                import `google.genai` (known debt); services reach them through `app/services/adapters.py`.
schemas/*.json                  domain configuration (fields, routing, alerts, layout, analytics)
```
- A loop over records, a date diff, a DB/vector call or a model call in `app/ui/` or a router = bug.
- Domain code never imports from `app/reporting/` exporters, `streamlit`, `fastapi` or a model SDK.

## 4. Where things go
| Need | Put it in |
|---|---|
| New domain/doc type/field/alert/keyword/expiry rule/layout/chat wording | `schemas/*.json` + validation in `registry._parse_schema` |
| Numeric/date derivation | `app/extraction/calculators.py` (+ op in `registry.COMPUTE_OPS`) |
| Parsing of numbers/dates/codes | `app/extraction/normalizer.py` (single implementation) |
| Orchestration / use-case | `app/services/` |
| Persistence | `app/storage/` (scoped connections, `?` params, UUID ids, ISO dates) |
| Model calls | Today: `app/ai/gemini.py`, behind the ports/adapters in `app/services/`. Phase 3 (planned): `app/ai/providers/` behind the Protocols in `base.py` |
| Exports | `app/reporting/*` (layout from `SchemaDef.layout`, scope via `resolve_scope`) |

## 5. Contracts that never change silently (ask first)
- Field status: `EXTRACTED | EDITED | CALCULATED | UNCERTAIN | MISSING`. Derivations never overwrite
  `EXTRACTED`/`EDITED`. A new status is an architecture change.
- Public signatures: `extract_structured_data`, `merge_result`, `run_batch_extraction`,
  `build_rag_prompt`, `get_chroma_collection`, `app/extraction/schemas.py` shim. New params only as
  optional keywords.
- Identity: new code keys documents by `document_id`; `source_document` is a display name only.
- Tenancy (decided 2026-11-01): every table, vector collection and repository call carries `tenant_id`.
  Single-company on-prem installs use the configured default tenant (`DEFAULT_TENANT_ID`).
- Embedding dimension is model-specific: a model change = a new collection, never a mixed one.
- No LangChain / LlamaIndex. No new runtime dependency or service without the user's explicit go.

## 6. Workflow
1. `/plan-change <goal>` first for anything touching more than one module: files, invariants at risk,
   tests to write. No code until the plan is accepted.
2. Step A: domain/service logic + offline tests (fakes, `isolated_database`). Step B: `check_health`.
   Step C: wire UI / router.
3. `/review-invariants` before declaring done. `/milestone` after a significant step.
4. Commit only when asked. Conventional messages (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`).
5. Decisions that change structure → a new ADR in `docs/adr/` (template `0000-template.md`).

## 7. Language
- Code, comments, docstrings, commit messages, docs: **English**.
- User-facing strings (UI, reports, alert texts, prompts' Italian sections): **Italian**.
- Existing Persian comments: translate to English when you touch that function, nowhere else.

## 8. Known debt (verify before relying on it)
See `docs/adr/0001-phase2-service-layer.md` → "Findings F1–F16".
