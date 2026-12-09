# ADR 0016: hierarchical child schemas (one record per permit condition)

- Date: 2026-12-09
- Status: accepted (plan and the three open questions approved 2026-12-09)

## Context
`regulatory_authorization` (`schemas/iso_14001.json`) asks for one consolidated record per authorization act. The
conditions of the act that carry a deadline were one string field, `prescrizioni_con_scadenza`: "ONE item per line ...
`<verbatim text> || <deadline as written>`". A record is a flat set of fields everywhere, so:

- **No identity per condition.** Review, the audit trail and the deadlines address a field of a record. Eight conditions
  were one value: an edit to one of them rewrote the blob, and the audit event held the whole text before and after.
- **No deadline.** Only `data_scadenza` (the validity of the act) declares an `alert`. A condition due on 31/12/2026 was
  never a deadline: nothing normalised it, nothing alerted, and it was absent from "Scadenze & Azioni".
- **No responsible person.** The text had room for one only by luck of the wording.
- **Parsing in the exporters.** The Word section split the string on newlines and on `||` (`word_exporter.py`, the
  `"table"` branch of `word_sections`), and `excel_exporter.py` / `platform_excel_exporter.py` printed the blob in one
  wrapped cell. A format agreed between a prompt and an exporter, with no check in between.
- **Chat.** `build_document_structured_context` walks `schema.fields` and `schema.computed`, so the blob reached the chat
  only because it was a field.

## Decision
A schema may declare **child sets** in `schemas/*.json`: `children.<set>` with its own `fields` (same types and `alert`
rules as a record's), `label`, `description`, `sheet_title` and an optional `legacy_flat`. A record carries
`children: {set: [child, ...]}`; a child is `{child_key, source_page, fields, warnings}` and its fields have the same
five statuses. `iso_14001::regulatory_authorization` declares `prescrizioni_con_scadenza` with `testo` (required),
`scadenza_testo`, `scadenza` (date, `alert` 60/30/15 days, labelled by `testo` and `responsabile`) and `responsabile`.
The flat field is removed from `fields`.

**Registry (`registry._parse_schema`).** `ChildDef`, `SchemaDef.children` (empty for every flat schema). Rejected, each with
a message naming `<file>: <schema>.children.<set>.<key>`: a set that clashes with a field, a set with no fields, an
unknown key (`computed`, `derived_dates` and `layout` are not supported on children), a bad field type, an `alert` on a
non-date, a `label_field` that is not a field of the child, a bad `sheet_title`, a malformed `legacy_flat`. A
`layout.word_sections` entry may name a child set and then only as a `table`.

**Domain (`app/domain/models.py`).** `ChildRecord`; `Record.children` is omitted by `to_dict()` when empty, so a flat record
round-trips unchanged. A set that was extracted and found nothing is present and empty: that distinguishes it from a
record stored before this ADR (no `children` key). `child_key` is unique inside its set. Storage is unchanged: records
already persist as `record_json` on SQLite and PostgreSQL, so there is no migration and no new table (no new RLS policy).

**Extraction.** The model returns `raw_value` strings only, as for fields. `normalize_children` applies `normalize_field` to
each child field; an entry whose fields are all missing is dropped; the key is `c<n>` by position among the kept entries and
is assigned once. Child warnings are `missing_required:<field>` on the child and
`missing_required:<set>[<child_key>].<field>` on the record. The prompt of a flat schema is byte-identical to before (a
test pins it). The date field's description tells the model to return null for a relative term; the term goes to
`scadenza_testo`. A relative phrase that still lands in the date field becomes `UNCERTAIN` with the text kept: **a date is
never computed or guessed** (Principle 1).

**Deadlines (`app/alerts/deadlines.py`).** One deadline per alert date field of each child with a trusted status and a valid
ISO date. Id: UUID5 of `ckd|<module>|<schema>|<document_id>|<record_key>|<set>|<child_key>|<field>` (`ck|` with the display
name when there is no upload id), a key space disjoint from `rk`, `rkd` and the legacy keys. It depends on the keys, never
on a value, so correcting the text, the date or the responsible person keeps the id and the alert history. Without a
`record_key` (a hand-added record) the legacy key is used with `<set>[<child_key>].<field>` as the field, so siblings with the
same text stay apart. A child without a `child_key` is skipped. The stored `field_name` is `<set>.<field>`; the page is the
child's own. `responsabile` is a label in the description and in the "Responsabile" column (the child's own, else the
record's); it is not an alert recipient.

**Review.** Each set has its own grid: `_rid` (the position of the record in the record grid), `_cid` (the `child_key`),
`source_document`, `source_page`, then the child fields. `dataframe_to_records(..., child_frames=None)`: without frames
the children pass through untouched; a set not given keeps its children. An unchanged cell keeps its status, an edit becomes
`EDITED` and is normalised again, a row removed from its grid is removed, and a new row gets a key `m<8 hex>` (never
`c<n>`, never a key that was ever used, so a deadline id cannot be inherited from a deleted condition). A new row left blank
is dropped; an existing child blanked by the reviewer stays, as MISSING. A row that points at no record, names a child
its record does not have or names one twice raises `ValueError` with an Italian message naming the row (the services
turn it into `ReviewRejected`): nothing is guessed. A child row of a record that was removed from the record grid is
refused the same way, so a record is deleted by removing its child rows first (the UI has no shortcut for it yet). A
record added by hand starts with empty child sets.

**Audit.** A `ReviewEdit` per field, `field_name = <set>[<child_key>].<field>`, `record_key` of the record, the child's page;
reasons `child_added` / `child_deleted`, or the reason of the whole row (`row_added`, `row_deleted`) when the record itself
was added or deleted. The review tables are unchanged. A re-extraction audits an `EDITED` child value it discards
(`reextracted`), matched by `child_key`, and a blank reviewer is refused before the model call as for fields.

**API.** Additive: `ReviewGridOut.children` (set -> columns and rows, the columns always listed) and an optional
`ReviewSaveIn.children`. `grid_version` already hashes the children, so the stale-grid check covers them.

**Reports.** `app/reporting/common.child_rows` is the one reader of children. A record that has a `children` key is
authoritative; only a record with none (stored before this ADR) is converted from its flat text with the set's
`legacy_flat` (`separator`, `fields`): the parts become text in the declared fields and nothing is parsed, so no date comes out
of them. Word: the section is a table of the child fields (a column no row has a value for is left out, an unreadable
value is printed as written), rows in record order, never merged across documents. Excel (both exporters): one sheet per
set, titled `sheet_title`, made unique, a status column only when the schema shows it, no sheet when no record has a child;
the record sheet loses the blob column. The earliest child due date counts for the document's due date in "Registro Documenti".

**Chat.** The structured context lists each child under its set, numbered, with the status named only when it is not
`EXTRACTED`. A record is still kept or dropped whole under the budget.

## Consequences
- A condition is addressable: it has a status, an audit trail, a deadline with the alert history, and a row in the reports.
- A child key is positional (`c<n>`). A re-extraction can put another condition under the same key, which then inherits the
  deadline id and its alert log. The parent `record_key` (page + position) has the same weakness today; it is accepted
  rather than keyed by text, because a text key would break the stability of an id through a review edit.
- Records stored before this ADR keep their conditions in the flat field, which is no longer a schema field: they render
  in Word and Excel (through `legacy_flat`), but they have no deadline, no child grid and no line in the chat's structured
  context until the document is extracted again (the document text is still retrievable). A review save does **not**
  drop the flat value: `dataframe_to_records` carries it through unchanged for every stored record whose schema declares
  `legacy_flat` for that name, with or without a `children` key (nothing else outside the schema is kept). This matters
  because the UI saves the grid on every rerun: without it, opening the review tab would have rewritten every legacy
  record without its conditions and without an audit event, and so would the save after a reviewer adds the first child.
  The grid shows no child row for such a record, and nothing is invented from the flat text. Deleting a whole record is
  audited for its flat text too (`row_deleted`, field named after the set).
  **Trade-off:** once a reviewer adds a child to a legacy record, `children` becomes authoritative: Word and Excel show
  only the new list and the old flat text is no longer shown, but it stays in storage as history and is never dropped
  by a later save. Re-extracting the document replaces the record altogether.
  The local `assistant.db` is demo data and PostgreSQL starts clean, so there is no migration.
- Children have no computed or derived fields, no routing and no analytics: a child set is a list of line items. A new
  child feature is a new decision.
- A record added by hand in the review grid has no children; they are added in a later review, by choosing the record.
- `app/ai/providers/` does not exist yet. When it does, `json_schema_for(schema)` must include the child sets, or a local
  model will be constrained to a schema that forbids them.
- Invariants: LLM bounded to text (P1, the date rule above); UI only renders and passes frames (P2); names and rules in
  `schemas/*.json`, no field or set name in Python (P3); storage and RLS untouched (P4); a removed document deactivates its
  child deadlines because they carry `source_document_id` (P5); tests only grow (P6). CLAUDE.md §5: no new status; public
  extraction signatures unchanged (optional keywords only); documents still keyed by `document_id`; no new dependency.

## Alternatives considered
- **A separate schema for a condition, linked to its act.** Loses the consolidation rule (one act, one record), needs a
  parent link across schemas and a second routing decision for the same pages.
- **A new `children` table.** A storage migration on two backends and a new RLS policy, for rows that are always read and
  written with their record.
- **The flat string kept and parsed better.** Still no identity, status or audit per condition.
- **Computing a date from "entro 90 giorni dal rilascio".** Needs the release date and an interpretation of the phrase: a
  derivation the model or a guess would own. Rejected (Principle 1); a later ADR may add a deterministic rule.
- **A content-derived key (a hash of the text).** Changes when the reviewer corrects the text, so the deadline and its alert
  history would be lost on every correction.
- **`m` + max + 1 for a hand-added key.** Reuses the key of a deleted last child.
- **Routing the alert to the responsible person.** Needs a person-to-contact directory that does not exist.
