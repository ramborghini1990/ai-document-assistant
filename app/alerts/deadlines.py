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


def extract_deadlines_from_records(
    module_id: str,
    schema_name: str,
    records: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """
    استخراج سررسیدهای قطعی از رکوردهای بازبینی‌شده.
    تاریخ‌های نامعتبر یا گم‌شده نادیده گرفته می‌شوند.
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

            fdata = fields.get(fname, {})
            # فقط رکوردهای تأییدشده با مقدار معتبر ISO استخراج می‌شوند
            if fdata.get("status") not in ("EXTRACTED", "EDITED", "CALCULATED"):
                continue

            iso_date = fdata.get("normalized_value")
            if not iso_date or not isinstance(iso_date, str) or len(iso_date) != 10:
                continue

            # استخراج عنوان توصیفی از label_fields
            label_parts = []
            for lf in fdef.alert.get("label_fields", []):
                val = fields.get(lf, {}).get("normalized_value") or fields.get(lf, {}).get("raw_value")
                if val:
                    label_parts.append(str(val))

            desc_text = " — ".join(label_parts) if label_parts else f"{schema.label}: {fdef.label}"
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

    return out