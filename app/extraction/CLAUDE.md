# app/extraction — local rules

Loaded when Claude reads or edits files in this folder.

- This package is pure: no Streamlit, no FastAPI, no SQL, no model SDK. The only model access is the
  injected provider (`extract_fn=` / `providers=`), so every test can use a fake.
- The LLM returns `raw_value` strings only. Normalisation (`normalizer.py`), math (`calculators.py`)
  and derived dates are deterministic Python. Never ask a model for a number it could misread twice.
- One parser per concept. Numbers, dates, plates, EER/POD/PDR codes and P.IVA live in
  `normalizer.py`. If you find a second implementation elsewhere, flag it. Don't add a third.
- A value that is ambiguous (two numbers in one raw string, `31/02`, an unknown date shape) becomes
  `UNCERTAIN`, never a best guess.
- Grounding (target, NOT implemented: there is no `grounding.py` and nothing sets `ungrounded:<field>` yet): an
  `EXTRACTED` value must be locatable in the source page text, otherwise it becomes `UNCERTAIN`. Do not describe it
  as existing behaviour.
- `registry._parse_schema` must reject every malformed new JSON key with a message naming
  `<file>: <schema>.<key>` (child sets: `<file>: <schema>.children.<set>.<key>`). Add a test in
  `tests/test_registry.py` for each rejection.
- Prompt size (target, NOT implemented: `config.EXTRACTION_MAX_CHARS` does not exist; `_build_prompt` sends every
  page): long documents are meant to be windowed by page.
- Child records (ADR 0016): a line item with its own date, person or status is a `children.<set>` in the schema JSON,
  never a multi-line string split in an exporter. They are normalised by the same `normalize_field`; they have no
  computed or derived fields. `child_key` is assigned once (`c<n>` at extraction, `m<8 hex>` by hand) and never
  reused, because deadline ids and the audit trail derive from it. An all-empty child is dropped, a relative term
  ("entro 90 giorni") stays text and gives no date, and a review row that matches no child raises instead of guessing.
  The prompt of a flat schema must stay byte-identical (a test pins it).
