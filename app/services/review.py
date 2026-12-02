"""Human review of extracted records (replaces the data-editor block of the Streamlit module).

The grid is a view of the persisted records. Saving re-normalises every cell with the existing deterministic engine
(`dataframe_to_records`), diffs the outcome against what is stored, appends one audit event per changed field and then
saves the document's result. Saving an unchanged grid writes nothing, so a UI that submits the grid on every rerun
cannot flood the audit trail.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.extraction.registry import SchemaDef, resolve_schema
from app.extraction.review import dataframe_to_records, records_to_dataframe
from app.services.context import ServiceContext
from app.services.errors import ReviewRejected
from app.services.extraction import load_records
from app.services.ingestion import live_documents, stored_ids_by_name
from app.services.results import ReviewOutcome
from app.storage.protocols import ReviewEdit

ROW_ADDED = "row_added"
ROW_DELETED = "row_deleted"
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


def save_review_grid(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                     edited: pd.DataFrame) -> ReviewOutcome:
    """Persist the edited grid of one schema.

    - A row of the original grid keeps its document; its edited cells become EDITED and derived fields are recomputed.
    - A row added by hand must name one live document of the workspace in `source_document`; it gets that document's
      id. A blank or unknown name raises `ReviewRejected` and nothing is written (the id is never guessed).
    - A row removed from the grid is audited as per-field edits to MISSING with reason "row_deleted".
    Raises `ReviewRejected` before any write when the reviewer is blank or a row is invalid.
    """
    schema = _schema(module_id, schema_name)
    docs = live_documents(ctx, document_ids)
    by_name = stored_ids_by_name(docs)
    original = load_records(ctx, document_ids, module_id, schema_name)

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

    events = 0
    for document_id, doc_edits, records in plans:
        if doc_edits:                                     # audit first: a crash may over-report, never lose an edit
            events += len(ctx.repos.reviews.record_edits(document_id, doc_edits, reviewer_id=ctx.reviewer_id,
                                                         tenant_id=ctx.tenant_id))
        existing = ctx.repos.extractions.load_result(document_id, schema_name, tenant_id=ctx.tenant_id)
        ctx.repos.extractions.save_result(
            document_id,
            ExtractionResult(schema=schema_name, module_id=module_id, records=records,
                             errors=None if existing is None else existing.errors,
                             processed_documents=None if existing is None else existing.processed_documents),
            tenant_id=ctx.tenant_id)
    return ReviewOutcome(changed=True, saved_documents=len(plans), events=events)
