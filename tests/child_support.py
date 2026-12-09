"""Shared fixtures for the hierarchical child record tests (ADR 0016): a permit schema built in code and its records.

The schema is parsed from a dict (not read from schemas/*.json) so these tests pin the engine, not a JSON file.
"""
import copy
from typing import Any, Dict, List, Optional

from app.extraction.registry import SchemaDef, _parse_schema

MODULE, SCHEMA = "iso_14001", "permit"
SET = "prescrizioni"


def permit_raw() -> Dict[str, Any]:
    return {
        "label": "Permit", "description": "Permit with conditions.",
        "fields": {"numero": {"type": "string", "label": "Numero", "required": True},
                   "ente": {"type": "string", "label": "Ente"}},
        "children": {SET: {
            "label": "Prescrizioni", "description": "One entry per condition.", "sheet_title": "Prescrizioni",
            "legacy_flat": {"separator": "||", "fields": ["testo", "scadenza_testo"]},
            "fields": {
                "testo": {"type": "string", "label": "Testo", "required": True, "description": "Condition text."},
                "scadenza_testo": {"type": "string", "label": "Termine", "description": "As written."},
                "scadenza": {"type": "date", "label": "Scadenza", "description": "Explicit date only.",
                             "alert": {"thresholds_days": [60, 30], "label_fields": ["testo", "responsabile"]}},
                "responsabile": {"type": "string", "label": "Responsabile"},
            }}},
    }


def permit_schema() -> SchemaDef:
    return _parse_schema(MODULE, SCHEMA, permit_raw(), "test.json")


def fv(value: Optional[str], status: str = "EXTRACTED", norm: Any = ...) -> Dict[str, Any]:
    if value is None:
        return {"raw_value": None, "normalized_value": None, "status": "MISSING"}
    return {"raw_value": value, "normalized_value": value if norm is ... else norm, "status": status}


def child(key: str, testo: Optional[str], due: Optional[str] = None, due_text: Optional[str] = None,
          resp: Optional[str] = None, page: int = 2) -> Dict[str, Any]:
    warnings = [] if testo else ["missing_required:testo"]
    return {"child_key": key, "source_page": page, "warnings": warnings, "fields": {
        "testo": fv(testo), "scadenza_testo": fv(due_text), "scadenza": fv(due), "responsabile": fv(resp)}}


def parent(numero: str, kids: Optional[List[Dict[str, Any]]], record_key: str = "p1-r1", doc: str = "a.pdf",
           doc_id: Optional[str] = "doc-1", page: int = 1) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
        "source_document": doc, "source_page": page, "record_key": record_key,
        "fields": {"numero": fv(numero), "ente": fv(None)}, "warnings": []}
    if doc_id:
        rec["source_document_id"] = doc_id
    if kids is not None:
        rec["children"] = {SET: kids}
    return rec


def original_records() -> List[Dict[str, Any]]:
    """Two permits; both have a child `c1` (keys are unique inside a record only)."""
    return copy.deepcopy([
        parent("12", [child("c1", "Installare il misuratore", "2026-12-31", "entro il 31/12/2026", "Ing. Rossi", page=4),
                      child("c2", "Inviare il piano", None, "entro 90 giorni dal rilascio", "Resp. ambiente", page=1)]),
        parent("13", [child("c1", "Altra condizione", "2027-06-30", "30/06/2027", None, page=2)],
               record_key="p2-r1", page=2),
    ])


# ----------------------------------------------------------------------------- the real iso_14001 permit schema
PERMIT_ROUTE = ("iso_14001", "regulatory_authorization")
PERMIT_SET = "prescrizioni_con_scadenza"


def raw_condition(testo: Optional[str], due: Optional[str] = None, due_text: Optional[str] = None,
                  resp: Optional[str] = None, page: int = 1) -> Dict[str, Any]:
    """One condition as the model returns it (`raw_value` strings only)."""
    return {"source_page": page, "fields": {
        "testo": {"raw_value": testo}, "scadenza_testo": {"raw_value": due_text},
        "scadenza": {"raw_value": due}, "responsabile": {"raw_value": resp}}}


class PermitExtractor:
    """Stand-in for `extract_structured_data` on regulatory_authorization: one permit with configurable conditions,
    built through the real child normalization so the record shape is exactly the production one."""

    def __init__(self) -> None:
        self.calls: List[str] = []
        self.conditions: List[Dict[str, Any]] = [
            raw_condition("Installare il misuratore", "31/12/2026", "entro il 31/12/2026", "Ing. Rossi", page=2),
            raw_condition("Inviare il piano", None, "entro 90 giorni dal rilascio", "Resp. ambiente", page=1),
        ]

    def __call__(self, pages: List[Dict[str, Any]], schema_name: str, *, module_id: Optional[str] = None,
                 source_document: str = "", source_document_id: Optional[str] = None) -> Dict[str, Any]:
        from app.extraction.extractor import finalize_children, finalize_record, normalize_children, normalize_field
        from app.extraction.registry import resolve_schema
        self.calls.append(source_document)
        schema = resolve_schema(schema_name, module_id)
        raw = {"numero_atto_protocollo": "104-2531", "ente_rilascio": "Provincia di Torino"}
        fields = {n: normalize_field(f, raw.get(n)) for n, f in schema.fields.items()}
        warnings = finalize_record(schema, fields)
        children = normalize_children(schema, {PERMIT_SET: self.conditions}, 1)
        record: Dict[str, Any] = {
            "source_document": source_document, "source_page": 1, "record_key": "p1-r1", "fields": fields,
            "warnings": warnings + finalize_children(schema, children), "children": children,
            "source_document_id": source_document_id}
        return {"schema": schema_name, "module_id": module_id, "records": [record]}
