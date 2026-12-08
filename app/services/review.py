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
from app.extraction.review import dataframe_to_records, records_to_dataframe
from app.services.context import ServiceContext
from app.services.errors import ReviewRejected, StaleGrid
from app.services.extraction import Snapshot, build_payload, load_records, read_results
from app.services.ingestion import live_documents, stored_ids_by_name
from app.services.results import ReviewOutcome
from app.storage.errors import NotFound, ResultConflict
from app.storage.protocols import ResultWrite, ReviewEdit, ReviewEvent, StoredDocument

ROW_ADDED = "row_added"
ROW_DELETED = "row_deleted"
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
    return out


def _read(ctx: ServiceContext, document_ids: Sequence[str], module_id: str,
          schema_name: str) -> Tuple[List[StoredDocument], Snapshot, List[Dict[str, Any]]]:
    """One read of the workspace: its documents, their stored results and the records of the grid, in grid order. The
    version, the `_rid` pairing and the write are all based on this same read."""
    docs = live_documents(ctx, document_ids)
    results = read_results(ctx, docs)
    return docs, results, list(build_payload(results).get(module_id, {}).get(schema_name, {}).get("records", []))


def save_review_grid(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                     edited: pd.DataFrame) -> ReviewOutcome:
    """Persist the edited grid of one schema.

    - A row of the original grid keeps its document; its edited cells become EDITED and derived fields are recomputed.
    - A row added by hand must name one live document of the workspace in `source_document`; it gets that document's
      id. A blank or unknown name raises `ReviewRejected` and nothing is written (the id is never guessed).
    - A row removed from the grid is audited as per-field edits to MISSING with reason "row_deleted".
    Raises `ReviewRejected` before any write when the reviewer is blank or a row is invalid, `StaleGrid` when the
    stored records change while saving and `NotFound` when a document is removed meanwhile; nothing is written then.
    """
    schema = _schema(module_id, schema_name)
    return _save_grid(ctx, schema, module_id, _read(ctx, document_ids, module_id, schema_name), edited)


def _save_grid(ctx: ServiceContext, schema: SchemaDef, module_id: str,
               read: Tuple[List[StoredDocument], Snapshot, List[Dict[str, Any]]],
               edited: pd.DataFrame) -> ReviewOutcome:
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

    new_records = dataframe_to_records(edited, original, schema)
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


def save_review_rows(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                     rows: Sequence[Mapping[str, Any]], *, expected_version: Optional[str] = None) -> ReviewOutcome:
    """`save_review_grid` for rows given as mappings. Nothing is guessed: an unknown column is rejected, and a row
    that names an original (`_rid`) must carry every column, because a missing cell would silently blank the value.
    A row without `_rid` is a hand-added one: the cells it does not set are blank. Same rules and outcome as
    `save_review_grid` otherwise (an empty list deletes every row of the schema, audited as `row_deleted`).

    `expected_version` (from `grid_version`, taken when the caller read the grid): when given and different from the
    current one, raises `StaleGrid` before anything is written, because `_rid` is a position in the current records and
    would pair the edits with the wrong records. The version is checked against the same read the rows are paired
    with, and the write is refused (`StaleGrid`) when the stored records changed after that read (ADR 0011)."""
    schema = _schema(module_id, schema_name)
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
    return _save_grid(ctx, schema, module_id, read, edited)


def list_audit_events(ctx: ServiceContext, document_id: str, *, schema_name: Optional[str] = None,
                      record_key: Optional[str] = None) -> List[ReviewEvent]:
    """The review audit trail of one document, oldest first. Works after the document was removed; raises `NotFound`
    for an id that never existed for this tenant (a foreign tenant's document counts as unknown)."""
    if ctx.repos.documents.get(document_id, tenant_id=ctx.tenant_id, include_removed=True) is None:
        raise NotFound(f"document {document_id!r} not found")
    return list(ctx.repos.reviews.list_events(document_id, schema_name=schema_name, record_key=record_key,
                                              tenant_id=ctx.tenant_id))
