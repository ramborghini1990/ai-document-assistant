"""Human review of extracted records (replaces the data-editor block of the Streamlit module).

The grid is a view of the persisted records. Saving re-normalises every cell with the existing deterministic engine
(`dataframe_to_records`), diffs the outcome against what is stored and writes the changed results with one audit event
per changed field. Saving an unchanged grid writes nothing, so a UI that submits the grid on every rerun cannot flood
the audit trail. Results and events are one compare-and-set transaction against what was read (ADR 0011): a change
made by someone else in between raises `StaleGrid` and nothing is written.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import pandas as pd

from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.extraction.registry import SchemaDef, resolve_schema
from app.extraction.review import child_records_to_dataframe, dataframe_to_records, records_to_dataframe
from app.services.context import ServiceContext
from app.services.errors import ReviewRejected, StaleGrid
from app.services.extraction import Snapshot, build_payload, load_records, read_results
from app.services.ingestion import live_documents, stored_ids_by_name
from app.services.privacy import mask_reviewers
from app.services.results import ReviewOutcome
from app.storage.errors import NotFound, ResultConflict
from app.storage.protocols import ResultWrite, ReviewEdit, ReviewEvent, StoredDocument

ROW_ADDED = "row_added"
ROW_DELETED = "row_deleted"
CHILD_ADDED = "child_added"          # a child record (e.g. a permit condition) added by hand to an existing record
CHILD_DELETED = "child_deleted"      # a child record removed from an existing record
STALE_MESSAGE = "La griglia è cambiata dopo la lettura: ricarica i dati e ripeti le modifiche."
_ABSENT = FieldValue(raw_value=None, normalized_value=None, status=FieldStatus.MISSING)


def _schema(module_id: str, schema_name: str) -> SchemaDef:
    try:
        return resolve_schema(schema_name, module_id)
    except (ValueError, KeyError) as exc:
        raise ReviewRejected(f"Schema non valido: {module_id}::{schema_name}") from exc


def review_grid(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str) -> pd.DataFrame:
    """The current records of one schema as the review grid (hidden `_rid`, document, page, then the schema fields)."""
    schema = _schema(module_id, schema_name)
    return records_to_dataframe(load_records(ctx, document_ids, module_id, schema_name), schema)


def review_child_grid(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                      set_name: str) -> pd.DataFrame:
    """The child records of one child set as a review grid: hidden `_rid` (the position of the record in `review_grid`)
    and `_cid` (the child's key), then the document, the child's page and the child fields (ADR 0016)."""
    schema = _schema(module_id, schema_name)
    _check_child_sets(schema, [set_name])
    return child_records_to_dataframe(load_records(ctx, document_ids, module_id, schema_name), schema, set_name)


def _check_child_sets(schema: SchemaDef, names: Sequence[str]) -> None:
    for name in names:
        if name not in schema.children:
            raise ReviewRejected(f"Insieme di record figli sconosciuto: {schema.name}.{name}")


def _text(cell: Any) -> str:
    if cell is None or (not isinstance(cell, str) and pd.isna(cell)):
        return ""
    return str(cell).strip()


def _value(owner: str, data: Optional[Dict[str, Any]]) -> Optional[FieldValue]:
    if data is None:
        return None
    try:
        return FieldValue.from_dict(data)
    except ValueError as exc:
        raise ReviewRejected(f"{owner}: {exc}") from exc


def _field_edits(schema: SchemaDef, module_id: str, original: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]],
                 *, reason: Optional[str] = None) -> List[ReviewEdit]:
    """Field edits between an original record (None = a row added by hand) and its new version (None = deleted).
    A hand-added or deleted row is audited field by field, whatever the values, so the row operation is on record."""
    out: List[ReviewEdit] = []
    whole_row = original is None or new is None
    for name in schema.fields:
        old = _value(name, ((original or {}).get("fields") or {}).get(name))
        cur = _ABSENT if new is None else _value(name, (new.get("fields") or {}).get(name))
        if cur is None:
            cur = _ABSENT
        if old == cur:
            if not whole_row:
                continue
            old = None                                    # "had no value row": still a change worth auditing
        out.append(ReviewEdit(
            schema_name=schema.name, field_name=name, new_value=cur, old_value=old, module_id=module_id,
            record_key=(original or new or {}).get("record_key") or None,
            source_page=(original or {}).get("source_page"), reason=reason))
    if new is None:                                       # a deleted record also takes its legacy flat text with it
        for set_name, cdef in schema.children.items():
            legacy = _value(set_name, ((original or {}).get("fields") or {}).get(set_name)) if cdef.legacy_flat else None
            if legacy is not None:
                out.append(ReviewEdit(
                    schema_name=schema.name, field_name=set_name, new_value=_ABSENT, old_value=legacy,
                    module_id=module_id, record_key=(original or {}).get("record_key") or None,
                    source_page=(original or {}).get("source_page"), reason=reason))
    return out + _child_edits(schema, module_id, original, new, reason=reason)


def _children_by_key(record: Optional[Dict[str, Any]], set_name: str) -> Dict[str, Dict[str, Any]]:
    kids = ((record or {}).get("children") or {}).get(set_name) or []
    return {k["child_key"]: k for k in kids}


def _child_edits(schema: SchemaDef, module_id: str, original: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]],
                 *, reason: Optional[str]) -> List[ReviewEdit]:
    """Field edits of the child records of a record, one per field, named `<set>[<child_key>].<field>`. A child added
    or removed is audited field by field whatever the values (reason `child_added` / `child_deleted`, or the reason of
    the whole row when the record itself was added or deleted)."""
    out: List[ReviewEdit] = []
    for set_name, cdef in schema.children.items():
        old_kids, new_kids = _children_by_key(original, set_name), _children_by_key(new, set_name)
        for key in dict.fromkeys([*old_kids, *new_kids]):
            old_kid, new_kid = old_kids.get(key), new_kids.get(key)
            whole_row = old_kid is None or new_kid is None
            row_reason = reason or (CHILD_ADDED if old_kid is None else CHILD_DELETED if new_kid is None else None)
            for name in cdef.fields:
                path = f"{set_name}[{key}].{name}"
                old = _value(path, ((old_kid or {}).get("fields") or {}).get(name))
                cur = _ABSENT if new_kid is None else (_value(path, (new_kid.get("fields") or {}).get(name)) or _ABSENT)
                if old == cur:
                    if not whole_row:
                        continue
                    old = None                                # "had no value row": still a change worth auditing
                out.append(ReviewEdit(
                    schema_name=schema.name, field_name=path, new_value=cur, old_value=old, module_id=module_id,
                    record_key=(original or new or {}).get("record_key") or None,
                    source_page=(old_kid or new_kid or {}).get("source_page"), reason=row_reason))
    return out


def _read(ctx: ServiceContext, document_ids: Sequence[str], module_id: str,
          schema_name: str) -> Tuple[List[StoredDocument], Snapshot, List[Dict[str, Any]]]:
    """One read of the workspace: its documents, their stored results and the records of the grid, in grid order. The
    version, the `_rid` pairing and the write are all based on this same read."""
    docs = live_documents(ctx, document_ids)
    results = read_results(ctx, docs)
    return docs, results, list(build_payload(results).get(module_id, {}).get(schema_name, {}).get("records", []))


def save_review_grid(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                     edited: pd.DataFrame, *,
                     edited_children: Optional[Mapping[str, pd.DataFrame]] = None) -> ReviewOutcome:
    """Persist the edited grid of one schema.

    `edited_children` (optional, child set -> grid from `review_child_grid`) carries the edited child records (ADR 0016).
    A child set that is not given keeps its stored children; a child row added by hand gets a fresh key, a child row
    removed is removed, and each change is audited as `<set>[<child_key>].<field>`. A child row that points at no record
    of the grid or names a child its record does not have raises `ReviewRejected`.

    - A row of the original grid keeps its document; its edited cells become EDITED and derived fields are recomputed.
    - A row added by hand must name one live document of the workspace in `source_document`; it gets that document's
      id. A blank or unknown name raises `ReviewRejected` and nothing is written (the id is never guessed).
    - A row removed from the grid is audited as per-field edits to MISSING with reason "row_deleted".
    Raises `ReviewRejected` before any write when the reviewer is blank or a row is invalid, `StaleGrid` when the
    stored records change while saving and `NotFound` when a document is removed meanwhile; nothing is written then.
    """
    schema = _schema(module_id, schema_name)
    if edited_children is not None:
        _check_child_sets(schema, list(edited_children))
    return _save_grid(ctx, schema, module_id, _read(ctx, document_ids, module_id, schema_name), edited,
                      edited_children)


def _save_grid(ctx: ServiceContext, schema: SchemaDef, module_id: str,
               read: Tuple[List[StoredDocument], Snapshot, List[Dict[str, Any]]],
               edited: pd.DataFrame, edited_children: Optional[Mapping[str, pd.DataFrame]] = None) -> ReviewOutcome:
    docs, results, original = read
    schema_name = schema.name
    by_name = stored_ids_by_name(docs)

    rows = [row for _, row in edited.iterrows()]
    pairing: List[Optional[int]] = []
    for position, row in enumerate(rows):
        rid = _text(row.get("_rid"))
        index = int(rid) if rid.isdigit() and int(rid) < len(original) else None
        if index is None and _text(row.get("source_document")) not in by_name:
            raise ReviewRejected(f"Riga {position + 1}: seleziona un documento attivo per la nuova riga.")
        pairing.append(index)

    try:
        new_records = dataframe_to_records(edited, original, schema, edited_children)
    except ValueError as exc:
        raise ReviewRejected(f"Righe dei record figli non valide: {exc}") from exc
    for row, record, index in zip(rows, new_records, pairing):
        if index is None:                                 # hand-added: the chosen document gives the identity
            name = _text(row.get("source_document"))
            record["source_document"], record["source_document_id"] = name, by_name[name]
        if not record.get("source_document_id"):
            raise ReviewRejected(f"Record senza identità del documento: {record.get('source_document')}")

    edits: Dict[str, List[ReviewEdit]] = {}
    for record, index in zip(new_records, pairing):
        if index is None:
            edits.setdefault(record["source_document_id"], []).extend(
                _field_edits(schema, module_id, None, record, reason=ROW_ADDED))
        else:
            old = original[index]
            edits.setdefault(old["source_document_id"], []).extend(_field_edits(schema, module_id, old, record))
    for index in sorted(set(range(len(original))) - {i for i in pairing if i is not None}):
        gone = original[index]
        edits.setdefault(gone["source_document_id"], []).extend(
            _field_edits(schema, module_id, gone, None, reason=ROW_DELETED))

    old_by_doc: Dict[str, List[Dict[str, Any]]] = {}
    new_by_doc: Dict[str, List[Dict[str, Any]]] = {}
    for record in original:
        old_by_doc.setdefault(record["source_document_id"], []).append(record)
    for record in new_records:
        new_by_doc.setdefault(record["source_document_id"], []).append(record)

    plans: List[Tuple[str, List[ReviewEdit], Tuple[Record, ...]]] = []
    for document_id in dict.fromkeys(list(old_by_doc) + list(new_by_doc)):
        try:
            records = tuple(Record.from_dict(r) for r in new_by_doc.get(document_id, []))
            before = [Record.from_dict(r).to_dict() for r in old_by_doc.get(document_id, [])]
        except ValueError as exc:
            raise ReviewRejected(str(exc)) from exc
        if before != [r.to_dict() for r in records]:
            plans.append((document_id, edits.get(document_id, []), records))

    if not plans:
        return ReviewOutcome(changed=False, saved_documents=0, events=0)
    if not ctx.reviewer_id.strip():
        raise ReviewRejected("Impossibile salvare la revisione: revisore non identificato.")

    writes: List[ResultWrite] = []
    for document_id, doc_edits, records in plans:
        existing = results.get(document_id, {}).get(schema_name)
        writes.append(ResultWrite(
            document_id,
            ExtractionResult(schema=schema_name, module_id=module_id, records=records,
                             errors=None if existing is None else existing.errors,
                             processed_documents=None if existing is None else existing.processed_documents),
            existing, tuple(doc_edits)))
    try:
        events = ctx.repos.extractions.replace_results(writes, reviewer_id=ctx.reviewer_id, tenant_id=ctx.tenant_id)
    except ResultConflict as exc:
        raise StaleGrid(STALE_MESSAGE) from exc
    return ReviewOutcome(changed=True, saved_documents=len(plans), events=len(events))


# ----------------------------------------------------------------------------- JSON adapters (API)
def review_rows(ctx: ServiceContext, document_ids: Sequence[str], module_id: str,
                schema_name: str) -> List[Dict[str, Any]]:
    """`review_grid` as plain rows (column -> display text), so a transport layer needs no DataFrame."""
    grid = review_grid(ctx, document_ids, module_id, schema_name)
    return [{str(column): value for column, value in row.items()} for row in grid.to_dict(orient="records")]


def _version(records: Sequence[Mapping[str, Any]]) -> str:
    canonical = json.dumps(records, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def grid_version(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str) -> str:
    """A fingerprint of the stored records the review grid is built from (SHA-256 of their canonical JSON, in grid
    order). It changes whenever a record is added, removed, re-extracted or reviewed, so a caller that holds a grid can
    tell that its row positions (`_rid`) are no longer valid."""
    _schema(module_id, schema_name)
    return _version(load_records(ctx, document_ids, module_id, schema_name))


def review_child_rows(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                      set_name: str) -> List[Dict[str, Any]]:
    """`review_child_grid` as plain rows (column -> display text)."""
    grid = review_child_grid(ctx, document_ids, module_id, schema_name, set_name)
    return [{str(column): value for column, value in row.items()} for row in grid.to_dict(orient="records")]


def review_child_grids(ctx: ServiceContext, document_ids: Sequence[str], module_id: str,
                       schema_name: str) -> Dict[str, Dict[str, Any]]:
    """Every child set of the schema as `{set: {"columns": [...], "rows": [...]}}` (plain rows, as `review_child_rows`).
    The columns are always listed, so a client can add a row to a set that has none. `{}` for a flat schema."""
    schema = _schema(module_id, schema_name)
    records = load_records(ctx, document_ids, module_id, schema_name)
    out: Dict[str, Dict[str, Any]] = {}
    for set_name in schema.children:
        grid = child_records_to_dataframe(records, schema, set_name)
        out[set_name] = {"columns": [str(c) for c in grid.columns],
                         "rows": [{str(column): value for column, value in row.items()}
                                  for row in grid.to_dict(orient="records")]}
    return out


def _child_frames(schema: SchemaDef, edited_children: Optional[Mapping[str, Sequence[Mapping[str, Any]]]]
                  ) -> Optional[Dict[str, pd.DataFrame]]:
    """Child rows given as mappings -> child grids, with the same rules as the record rows: an unknown column is
    rejected, and a row that names an existing child (`_cid`) must carry every column."""
    if edited_children is None:
        return None
    _check_child_sets(schema, list(edited_children))
    frames: Dict[str, pd.DataFrame] = {}
    for set_name, rows in edited_children.items():
        columns = [str(c) for c in child_records_to_dataframe([], schema, set_name).columns]
        for position, row in enumerate(rows, start=1):
            unknown = sorted(str(key) for key in row if key not in columns)
            if unknown:
                raise ReviewRejected(f"Riga {position} di {set_name}: colonne sconosciute: {', '.join(unknown)}")
            if _text(row.get("_cid")):
                missing = [c for c in columns if c not in row]
                if missing:
                    raise ReviewRejected(f"Riga {position} di {set_name}: colonne mancanti: {', '.join(missing)}")
        frames[set_name] = pd.DataFrame([{c: row.get(c, "") for c in columns} for row in rows], columns=columns,
                                        dtype="object")
    return frames


def save_review_rows(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                     rows: Sequence[Mapping[str, Any]], *, expected_version: Optional[str] = None,
                     edited_children: Optional[Mapping[str, Sequence[Mapping[str, Any]]]] = None) -> ReviewOutcome:
    """`save_review_grid` for rows given as mappings. Nothing is guessed: an unknown column is rejected, and a row
    that names an original (`_rid`) must carry every column, because a missing cell would silently blank the value.
    A row without `_rid` is a hand-added one: the cells it does not set are blank. Same rules and outcome as
    `save_review_grid` otherwise (an empty list deletes every row of the schema, audited as `row_deleted`).

    `expected_version` (from `grid_version`, taken when the caller read the grid): when given and different from the
    current one, raises `StaleGrid` before anything is written, because `_rid` is a position in the current records and
    would pair the edits with the wrong records. The version is checked against the same read the rows are paired
    with, and the write is refused (`StaleGrid`) when the stored records changed after that read (ADR 0011).

    `edited_children` (child set -> rows from `review_child_rows`) carries the edited child records as in
    `save_review_grid`; a child row with `_cid` must carry every column, a new one (no `_cid`) sets only what it needs."""
    schema = _schema(module_id, schema_name)
    child_frames = _child_frames(schema, edited_children)
    read = _read(ctx, document_ids, module_id, schema_name)
    if expected_version is not None and expected_version != _version(read[2]):
        raise StaleGrid(STALE_MESSAGE)
    columns = [str(c) for c in records_to_dataframe([], schema).columns]
    for position, row in enumerate(rows, start=1):
        unknown = sorted(str(key) for key in row if key not in columns)
        if unknown:
            raise ReviewRejected(f"Riga {position}: colonne sconosciute: {', '.join(unknown)}")
        if _text(row.get("_rid")):
            missing = [c for c in columns if c not in row]
            if missing:
                raise ReviewRejected(f"Riga {position}: colonne mancanti: {', '.join(missing)}")
    edited = pd.DataFrame([{c: row.get(c, "") for c in columns} for row in rows], columns=columns, dtype="object")
    return _save_grid(ctx, schema, module_id, read, edited, child_frames)


def list_audit_events(ctx: ServiceContext, document_id: str, *, schema_name: Optional[str] = None,
                      record_key: Optional[str] = None) -> List[ReviewEvent]:
    """The review audit trail of one document, oldest first. Works after the document was removed; raises `NotFound`
    for an id that never existed for this tenant (a foreign tenant's document counts as unknown)."""
    if ctx.repos.documents.get(document_id, tenant_id=ctx.tenant_id, include_removed=True) is None:
        raise NotFound(f"document {document_id!r} not found")
    events = ctx.repos.reviews.list_events(document_id, schema_name=schema_name, record_key=record_key,
                                           tenant_id=ctx.tenant_id)
    return mask_reviewers(ctx, events)               # an erased reviewer shows as an alias; the rows never change (ADR 0020)
