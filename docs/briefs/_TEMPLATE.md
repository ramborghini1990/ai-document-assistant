# Feature Brief: <Feature Name>

- **Priority:** P1 | P2 | P3
- **Size:** S | M
- **Requested by:** <Name / Role>
- **Date:** YYYY-MM-DD

---

## 1. Problem
<1 sentence describing the user's pain point or operational gap.>

## 2. Acceptance Criteria
- [ ] <Observable, testable behavior 1>
- [ ] <Observable, testable behavior 2>
- [ ] <Error/edge case handled gracefully (e.g., missing data stays `MISSING` / `None`, never `0`)>

## 3. Out of Scope
- <Explicitly state what we are NOT building in this iteration.>

## 4. Architect & Guardrail Check
- **Modules / Files touched:** `schemas/*.json` | `app/extraction/` | `app/rag/` | `app/alerts/` | `app/reporting/` | `app/ui/`
- **Storage impact:** `assistant.db` (tables: `<none / table_name>`) | `chroma_data/` (`<none / collection>`)
- **Zero-Hallucination & Deterministic Math:** <Confirm no LLM arithmetic; any new derivation uses `calculators.py` / `normalizer.py`.>
- **Architecture Decision:** `DECISIONS.md` ADR needed? (`No` | `Yes — ADR-NNN`)

## 5. Test & Verification Plan
- **Offline `pytest` cases:** `<tests/test_*.py>` using `isolated_database` and mocked LLM/notifier calls (no live API).
- **Gate:** `python check_health.py` exits `0` (all schema validations and offline tests green).