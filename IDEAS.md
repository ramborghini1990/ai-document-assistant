# IDEAS — Parking Lot (ai-document-assistant)

Rule: a new idea that comes up in the middle of a task is recorded here instead of changing the current task, so it can be reviewed at the monthly review or the next sprint planning.

---

## Ideas pending review

_None at the moment._

---

## Done

| Date added | Idea | Why it matters | Rough size (S/M/L) | Done | Where and what was built |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 2026-11-24 | Hybrid search (BM25 + dense) + re-ranking in RAG | Higher accuracy on exact codes such as EER codes and vehicle plates | M | 2026-12-09 | ADR 0017: BM25 + dense vectors fused with RRF, with identifiers recognised by shape (EER codes, `number/year`, ...). Not built: a separate re-ranking model; vehicle plates are not among the recognised shapes. |
| 2026-11-24 | Split `prescrizioni_con_scadenza` into a child schema | Link the deadlines of permit conditions directly to the deadline radar | M | 2026-12-09 | ADR 0016: hierarchical child records, one record and one deadline per permit condition. |
| 2026-11-24 | Move heavy extraction tasks to the background (async) | Stop the UI from freezing when many files are uploaded | L | 2026-12-02 | ADR 0003: background jobs (`worker/`, Celery + Redis) and `/v1/jobs` endpoints for ingestion and extraction. Not done: the Streamlit UI does not submit jobs and still runs ingestion and extraction in its own process. |
