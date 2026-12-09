"""Extracts actionable deadlines from reviewed records and schemas."""
import uuid
from typing import Any, Dict, List, Optional
from app.extraction.registry import resolve_schema, SchemaDef

NAMESPACE_DEADLINE = uuid.uuid5(uuid.NAMESPACE_DNS, "ai-document-assistant.deadlines")


def make_deadline_id(module_id: str, schema_name: str, doc: str, page: int, field_name: str, desc: str,
                     document_id: Optional[str] = None) -> str:
    """Deterministic unique id (UUID5) of a deadline.

    With `document_id` the id is scoped to that upload and the display name `doc` is NOT part of the key,
    so two uploads with the same file name never share a deadline. The 'did' prefix keeps this key space
    disjoint from the legacy name-based keys, which are unchanged when `document_id` is None.
    """
    if document_id:
        key = f"did|{module_id}|{schema_name}|{document_id}|{page}|{field_name}|{desc}"
    else:
        key = f"{module_id}|{schema_name}|{doc}|{page}|{field_name}|{desc}"
    return str(uuid.uuid5(NAMESPACE_DEADLINE, key))


def make_record_deadline_id(module_id: str, schema_name: str, doc: str, record_key: str, field_name: str,
                            document_id: Optional[str] = None) -> str:
    """
    Stable deadline id for records that carry a `record_key` (assigned once at extraction time).
    It does NOT depend on any field value, so correcting a label field (supplier, employee name...) or the
    description during review keeps the same id and the alert_log de-duplication history.
    The 'rk' prefix keeps this key space disjoint from the legacy `make_deadline_id` keys; with `document_id`
    the key uses the 'rkd' prefix and the upload id instead of the display name `doc`.
    """
    if document_id:
        key = f"rkd|{module_id}|{schema_name}|{document_id}|{record_key}|{field_name}"
    else:
        key = f"rk|{module_id}|{schema_name}|{doc}|{record_key}|{field_name}"
    return str(uuid.uuid5(NAMESPACE_DEADLINE, key))


def make_child_deadline_id(module_id: str, schema_name: str, doc: str, record_key: str, set_name: str,
                           child_key: str, field_name: str, document_id: Optional[str] = None) -> str:
    """
    Stable deadline id of one child record (e.g. one permit condition), ADR 0016.
    It depends on the parent `record_key`, the child set, the `child_key` (assigned once at extraction and never
    reused) and the date field, never on a field value: correcting a condition's text, responsible person or date
    in review keeps the id and the alert_log history. The 'ck' prefix (with `document_id`: 'ckd' and the upload id
    instead of the display name `doc`) keeps this key space disjoint from the record and legacy ids.
    """
    if document_id:
        key = f"ckd|{module_id}|{schema_name}|{document_id}|{record_key}|{set_name}|{child_key}|{field_name}"
    else:
        key = f"ck|{module_id}|{schema_name}|{doc}|{record_key}|{set_name}|{child_key}|{field_name}"
    return str(uuid.uuid5(NAMESPACE_DEADLINE, key))


_TRUSTED_STATUSES = ("EXTRACTED", "EDITED", "CALCULATED")


def _iso_due_date(fdata: Any) -> Optional[str]:
    """The ISO date of a field, only when its status is trusted and the value has the ISO length; else None."""
    if not isinstance(fdata, dict) or fdata.get("status") not in _TRUSTED_STATUSES:
        return None
    iso_date = fdata.get("normalized_value")
    return iso_date if isinstance(iso_date, str) and len(iso_date) == 10 else None


def _label_text(fields: Dict[str, Any], label_fields: List[str], fallback: str) -> str:
    """Descriptive title of a deadline built from its label fields (the fallback when none has a value)."""
    parts = []
    for lf in label_fields:
        val = (fields.get(lf) or {}).get("normalized_value") or (fields.get(lf) or {}).get("raw_value")
        if val:
            parts.append(str(val))
    return " — ".join(parts) if parts else fallback


def _child_deadlines(schema: SchemaDef, module_id: str, rec: Dict[str, Any], src_doc: str, src_page: Any,
                     doc_id: Optional[str]) -> List[Dict[str, Any]]:
    """One deadline per alert date field of every child of the record. A child without a usable `child_key` is
    skipped: a key is never guessed. A child's own page is used when valid, else the record's page."""
    out: List[Dict[str, Any]] = []
    raw_sets = rec.get("children")
    if not schema.children or not isinstance(raw_sets, dict):
        return out
    record_key = rec.get("record_key")
    for set_name, cdef in schema.children.items():
        entries = raw_sets.get(set_name)
        for child in entries if isinstance(entries, list) else []:
            if not isinstance(child, dict):
                continue
            child_key = child.get("child_key")
            cfields = child.get("fields")
            if not isinstance(child_key, str) or not child_key.strip() or not isinstance(cfields, dict):
                continue
            page = child.get("source_page")
            child_page = page if isinstance(page, int) and not isinstance(page, bool) and page > 0 else src_page
            for fname, fdef in cdef.fields.items():
                if not fdef.alert:
                    continue
                iso_date = _iso_due_date(cfields.get(fname))
                if not iso_date:
                    continue
                desc_text = _label_text(cfields, fdef.alert.get("label_fields", []), f"{cdef.label}: {fdef.label}")
                if record_key:
                    d_id = make_child_deadline_id(module_id, schema.name, src_doc, str(record_key), set_name,
                                                  child_key, fname, doc_id)
                else:   # parent without a record_key (legacy, or a row added by hand): the child_key keeps siblings apart
                    d_id = make_deadline_id(module_id, schema.name, src_doc, child_page,
                                            f"{set_name}[{child_key}].{fname}", desc_text, doc_id)
                deadline: Dict[str, Any] = {
                    "id": d_id,
                    "module_id": module_id,
                    "schema_name": schema.name,
                    "field_name": f"{set_name}.{fname}",
                    "description": desc_text,
                    "due_date": iso_date,
                    "thresholds": fdef.alert.get("thresholds_days", [30, 15, 7]),
                    "source_document": src_doc,
                    "source_page": child_page,
                    "child_set": set_name,
                    "child_key": child_key,
                }
                if doc_id:
                    deadline["source_document_id"] = doc_id
                out.append(deadline)
    return out


def extract_deadlines_from_records(
    module_id: str,
    schema_name: str,
    records: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    Extract the firm deadlines of the reviewed records: one per alert date field of the record and one per alert
    date field of each of its child records (ADR 0016). Invalid or missing dates are ignored; a deadline is never
    derived from text such as "entro 90 giorni".
    """
    schema: SchemaDef = resolve_schema(schema_name, module_id)
    out = []

    for rec in records:
        src_doc = rec.get("source_document") or "-"
        src_page = rec.get("source_page") or 1
        fields = rec.get("fields", {})
        raw_doc_id = rec.get("source_document_id")      # identity of the upload; absent on legacy records
        doc_id: Optional[str] = raw_doc_id if isinstance(raw_doc_id, str) and raw_doc_id.strip() else None

        for fname, fdef in schema.fields.items():
            if not fdef.alert:
                continue

            # only reviewed/trusted values with a valid ISO date become deadlines
            iso_date = _iso_due_date(fields.get(fname, {}))
            if not iso_date:
                continue

            desc_text = _label_text(fields, fdef.alert.get("label_fields", []), f"{schema.label}: {fdef.label}")
            thresholds = fdef.alert.get("thresholds_days", [30, 15, 7])

            record_key = rec.get("record_key")
            if record_key:
                d_id = make_record_deadline_id(module_id, schema_name, src_doc, str(record_key), fname, doc_id)
            else:  # legacy records (extracted before record_key existed) and rows added by hand in review
                d_id = make_deadline_id(module_id, schema_name, src_doc, src_page, fname, desc_text, doc_id)

            deadline: Dict[str, Any] = {
                "id": d_id,
                "module_id": module_id,
                "schema_name": schema_name,
                "field_name": fname,
                "description": desc_text,
                "due_date": iso_date,
                "thresholds": thresholds,
                "source_document": src_doc,
                "source_page": src_page
            }
            if doc_id:
                deadline["source_document_id"] = doc_id
            out.append(deadline)

        out.extend(_child_deadlines(schema, module_id, rec, src_doc, src_page, doc_id))

    return out
