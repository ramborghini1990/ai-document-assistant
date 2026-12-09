# Architecture Decision Records (DECISIONS.md)

> **Frozen at v2.6. This file is no longer updated; `docs/adr/` is the source of truth** (ADR `0001`–`0017` at v2.7).
> The numbers here (ADR-001…012) are an older, separate series: they are **not** the `docs/adr/` numbers. For example
> ADR-009 here (alert deduplication) is not `docs/adr/0009` (authentication and roles); its follow-up is
> `docs/adr/0012`. Figures below, such as test counts, are those of v2.6. For the current baseline see `CLAUDE.md` §1
> and `python check_health.py`.

This document records the key architectural and technical decisions made for the **inambiente · Document Intelligence & Compliance Platform** (`ai-document-assistant`) from Phase 0 through v2.6 (Phase 1 MVP completion and Phase 2 preparation).

---

## ADR-001: Framework-Free RAG Pipeline
- **Date:** 2026-09-10
- **Status:** Accepted
- **Context:** Rapidly building an enterprise RAG MVP requires full control over PDF/Office ingestion, chunking, prompt construction, and provenance tracking without hidden framework abstractions or breaking version churn.
- **Decision:** Implement the entire ingestion, chunking, embedding, and retrieval pipeline directly in pure Python using official SDKs (`google-genai`, `chromadb`, `pypdf`, `pymupdf`, `python-docx`, `openpyxl`).
- **Alternatives considered:** LangChain / LlamaIndex -> rejected due to heavy abstraction overhead, opaque prompt assembly, and difficulty enforcing strict provenance and zero-hallucination rules.
- **Consequences:** Slightly more boilerplate for document loaders and chunkers, but 100% transparent debugging, deterministic prompt boundaries, and zero third-party framework lock-in.
- **Review trigger:** Only if complex multi-hop agentic workflows are required in Phase 2+, though pure Python service orchestration remains preferred.

## ADR-002: Streamlit as Presentation-Only UI Layer
- **Date:** 2026-09-12
- **Status:** Accepted
- **Context:** The Phase 1 MVP needed a functional, interactive web workspace for document uploads, RAG chat, human-in-the-loop table editing, and report downloads with minimal frontend boilerplate.
- **Decision:** Use Streamlit (`app/ui/streamlit_app.py`, `theme.py`) strictly as a presentation layer, keeping all business logic, calculations, and database/vector calls in pure Python domain modules.
- **Alternatives considered:** React / Next.js + FastAPI -> deferred to Phase 2 to avoid premature frontend/backend split during rapid domain validation.
- **Consequences:** Fast MVP delivery and native Python integration (`st.data_editor`, `st.progress`). Working state currently lives in `st.session_state`, which blocks multi-worker horizontal scaling until Phase 2's `app/services/` and `app/storage/` migration.
- **Review trigger:** Upon entering Phase 2 (FastAPI + standalone frontend separation).

## ADR-003: Dual-Store Persistence (ChromaDB + SQLite WAL)
- **Date:** 2026-09-18
- **Status:** Accepted
- **Context:** The platform needs both semantic vector search over unstructured document chunks and relational ACID storage for users, conversations, company profiles, deadlines, and alert deduplication logs.
- **Decision:** Pair local persistent ChromaDB (`chroma_data/`) for vector embeddings with SQLite (`assistant.db`) configured in WAL mode (`PRAGMA journal_mode=WAL;`) and scoped context-manager connections.
- **Alternatives considered:** PostgreSQL + pgvector -> deferred to Phase 2 to keep Phase 1 zero-ops and locally portable without external database services.
- **Consequences:** Zero-config local persistence and immunity to common SQLite lockups during concurrent reads/writes. Requires migration to PostgreSQL in Phase 2 for multi-worker cloud deployments.
- **Review trigger:** When transitioning to FastAPI + Celery workers in Phase 2.

## ADR-004: Zero-Hallucination Deterministic Math & Derived Dates
- **Date:** 2026-10-05
- **Status:** Accepted
- **Context:** LLMs frequently hallucinate arithmetic (unit costs, consumption ratios, totals) and miscalculate statutory expiry dates (especially across leap years).
- **Decision:** Restrict LLMs strictly to text extraction and raw field capture. Execute all numeric derivations (`ratio`, `sum`, `diff`, `product` in `app/extraction/calculators.py`) and rule-based expiry dates (`derived_dates` via `relativedelta`) deterministically in Python, keeping unfound values as `None` (`MISSING`) rather than `0`.
- **Alternatives considered:** Prompting the LLM to compute totals and expiry dates -> rejected due to unacceptable compliance risk and non-deterministic outputs.
- **Consequences:** 100% auditable, reproducible calculations and clear provenance (`EXTRACTED`, `EDITED`, `CALCULATED`, `UNCERTAIN`, `MISSING`). Requires explicit whitelisted operators in `registry.COMPUTE_OPS`.
- **Review trigger:** Never for core compliance math; new operators are added to `calculators.py` as needed.

## ADR-005: Declarative `schemas/*.json` with Deterministic Routing
- **Date:** 2026-10-08
- **Status:** Accepted
- **Context:** Supporting 6+ corporate compliance domains (ISO 14001, Energy, Fleet Fuel, HR Training, Machinery, General) without hardcoding domain logic, field names, or keywords in Python.
- **Decision:** Externalize all domain definitions (fields, types, computed rules, `derived_dates`, `layout`, `analytics`, `chat.guidelines`, and `strong_keywords`/`keywords`) into `schemas/*.json`, validated fail-fast by `app/extraction/registry.py` and routed deterministically by `classify_document`.
- **Alternatives considered:** LLM-based document classification and hardcoded Python dataclasses -> rejected due to non-deterministic routing and code changes required per new document type.
- **Consequences:** New schemas or fields can be added via JSON with hot-reload support. Invalid schema keys fail immediately at load time rather than at runtime.
- **Review trigger:** When introducing hierarchical child schemas (e.g., `prescrizioni_con_scadenza`) in Phase 2.

## ADR-006: Scoped Word/Excel Reporting & Pro-Rata Analytics
- **Date:** 2026-10-15
- **Status:** Accepted
- **Context:** Exporting mixed-domain extractions caused cross-schema contamination in deliverables, and bimonthly utility bills skewed single-month consumption charts.
- **Decision:** Enforce module/schema isolation via `resolve_scope` (`app/reporting/common.py`), generate a 4-sheet executive Excel workbook (`platform_excel_exporter.py`) and styled Word reports (`word_exporter.py`) with embedded `matplotlib` PNG charts, and split multi-month bills pro-rata (`value / N`) across covered months in `analytics.py`.
- **Alternatives considered:** Single flat CSV/Excel dump or client-side charting -> rejected as insufficient for ISO 14001 audit deliverables.
- **Consequences:** Clean, audit-ready deliverables with like-for-like YoY comparisons. Added `matplotlib` as an explicit dependency in `requirements.txt`.
- **Review trigger:** When moving report generation to asynchronous background jobs in Phase 2.

## ADR-007: Human-in-the-Loop `st.data_editor` Review Roundtrip & `record_key`
- **Date:** 2026-10-20
- **Status:** Accepted
- **Context:** Extracted values require human verification and correction before official reporting, and editing a supplier/employee name previously altered the hashed deadline ID, causing duplicate alerts.
- **Decision:** Implement bidirectional `DataFrame <-> Record` conversion (`app/extraction/review.py`) that marks manual edits as `EDITED`, triggers deterministic recalculation, and preserves a stable `record_key` (`p<page>-r<n>`) assigned at extraction time so deadline IDs remain invariant across review edits.
- **Alternatives considered:** Hashing description text for deadline IDs -> rejected after discovering F3 (duplicate alert bug on typo fixes).
- **Consequences:** Preserves alert deduplication history across review edits. Legacy records without `record_key` fall back to the legacy ID generator for backward compatibility.
- **Review trigger:** When migrating to `document_id` and persistent `review_events` audit tables in Phase 2.

## ADR-008: Unified Number Parser & Ambiguity Guardrail
- **Date:** 2026-11-01
- **Status:** Accepted
- **Context:** Two separate number parsers (`normalizer.py` and `expansion.py`) disagreed on international/Italian formats (e.g., `"1,250.50"`), and strings with multiple numbers (e.g., `"IVA 22% su 1.234,00"`) silently extracted the first number.
- **Decision:** Consolidate all number parsing into `normalizer.py` (`_token_to_float`, `parse_number_token`, `count_standalone_numbers`), have `expansion.parse_number` delegate to it, and mark any numeric field containing multiple standalone numbers as `UNCERTAIN`.
- **Alternatives considered:** Maintaining separate report and extraction parsers -> rejected due to silent data discrepancies (F11).
- **Consequences:** Consistent numeric interpretation across extraction and reporting; ambiguous multi-figure strings are flagged for human review rather than guessed.
- **Review trigger:** When adding format-specific validators (P.IVA, POD, PDR) in Phase 3.

## ADR-009: Deadline Alerts Engine with UUID5 Deduplication & Simulation Guardrails
- **Date:** 2026-10-12
- **Status:** Accepted
- **Context:** Compliance deadlines must trigger timely email/SMS notifications without spamming recipients or falsely logging `sent` when SMTP/Twilio credentials are unconfigured.
- **Decision:** Extract deadlines with deterministic UUID5 IDs (`app/alerts/deadlines.py`), enforce a partial unique index (`ux_alert_sent`) in `alert_logs`, count unconfigured sends under `stats["simulated"]`, and expose `check_dispatch_readiness()` for transparent UI diagnostics.
- **Alternatives considered:** Best-effort email sending without DB deduplication -> rejected due to high risk of duplicate compliance alerts.
- **Consequences:** Safe dry-runs and zero false `sent` logs. Requires moving to an outbox pattern (`pending` -> `sent`/`failed`) with a distributed lock before Celery workers are introduced in Phase 2.
- **Review trigger:** Before enabling Celery background dispatch in Phase 2.
- **Update 2026-12-08:** reviewed and implemented. Delivery outbox, atomic claim and scheduled run for every tenant: `docs/adr/0012-alert-outbox-and-scheduler.md`.

## ADR-010: Isolated Pytest Fixtures & `check_health.py` Gate
- **Date:** 2026-10-14
- **Status:** Accepted
- **Context:** Automated tests must never touch the production `assistant.db`, hit the live Gemini API, or allow silent regressions across 10 schemas.
- **Decision:** Enforce an autouse `isolated_database` fixture (`tests/conftest.py`) redirecting `ASSISTANT_DB_PATH`, inject offline fakes (`extract_fn=`), and require `python check_health.py` (schema registry load + routing smoke test + DB init + the full offline pytest suite, 169 cases at v2.6) to exit 0 before any task is complete.
- **Alternatives considered:** Testing against live APIs or shared local DBs -> rejected due to cost, flakiness, and data corruption risks.
- **Consequences:** Fast (<4s), deterministic, 100% offline verification suite. Root-level `test_*.py` scripts are strictly excluded from the automated gate.
- **Review trigger:** When adding `tests/services/`, `tests/api/`, and `tests/golden/` in Phases 2 and 3.

## ADR-011: Centralized Config & Single-Project API Key Management
- **Date:** 2026-11-24
- **Status:** Accepted
- **Context:** Hardcoded model names, scattered environment lookups, and multiple overlapping Google AI Studio API keys caused rate-limit confusion and billing/deployment friction.
- **Decision:** Centralize all runtime settings, model names, and paths (`get_db_path()`) in `app/config.py` backed by `.env` / Streamlit Secrets, and consolidate web app Gemini usage onto a single billed Google AI Studio API key (keeping unrelated bots on separate keys).
- **Alternatives considered:** Hardcoding defaults in domain modules or sharing keys across unrelated projects -> rejected due to security and quota-isolation risks.
- **Consequences:** Clean environment portability between local Windows dev, Streamlit Cloud, and future Docker containers.
- **Review trigger:** When introducing `app/ai/providers/factory.py` for local vLLM/Ollama routing in Phase 3.

## ADR-012: Multi-Tenancy from Day One (Phase 2+)
- **Date:** 2026-11-01
- **Status:** Accepted
- **Context:** The platform must support both multi-tenant cloud SaaS deployments and isolated single-company on-premise installations without rewriting the data layer later.
- **Decision:** Design Phase 2 storage and vector layers so every table, repository call, and Chroma/vector collection carries `tenant_id`, using a configured `DEFAULT_TENANT_ID` for single-company on-prem installs.
- **Alternatives considered:** Deferring `tenant_id` until after FastAPI launch -> rejected because retrofitting tenancy across relational tables and vector collections is costly and error-prone.
- **Consequences:** Slightly more explicit repository signatures in Phase 2, but seamless support for both SaaS and sovereign on-prem deployments.
- **Review trigger:** During Phase 2 `app/storage/` and `api/deps.py` implementation.