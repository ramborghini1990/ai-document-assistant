"""Hierarchical child records at extraction time (ADR 0016): prompt, normalization, keys, warnings, round trips.

The model is always a fake. The permit schema is built in the test (not read from schemas/*.json) so these tests
pin the engine, not the content of a particular JSON file.
"""
import json
from typing import Any, Dict, List

import pytest

from app.domain.models import Record
from app.extraction import extractor
from app.extraction.extractor import (
    _build_prompt,
    extract_structured_data,
    finalize_children,
    normalize_children,
)
from app.extraction.pipeline import merge_result, run_batch_extraction
from app.extraction.registry import SchemaDef, _parse_schema, resolve_schema

MODULE = "iso_14001"
PAGES = [{"page_number": 1, "text": "Determina n. 12. Prescrizioni."}, {"page_number": 4, "text": "Sezione 4."}]


def _permit_schema() -> SchemaDef:
    raw = {
        "label": "Permit", "description": "Permit with conditions.",
        "fields": {"numero": {"type": "string", "label": "Numero", "required": True}},
        "children": {"prescrizioni": {
            "label": "Prescrizioni", "description": "One entry per condition.",
            "fields": {
                "testo": {"type": "string", "label": "Testo", "required": True, "description": "Condition text."},
                "scadenza_testo": {"type": "string", "label": "Termine", "description": "As written."},
                "scadenza": {"type": "date", "label": "Scadenza", "description": "Explicit date only.",
                             "alert": {"thresholds_days": [30], "label_fields": ["testo", "responsabile"]}},
                "responsabile": {"type": "string", "label": "Responsabile"},
            }}},
    }
    return _parse_schema(MODULE, "permit", raw, "test.json")


@pytest.fixture
def permit(monkeypatch) -> SchemaDef:
    schema = _permit_schema()
    monkeypatch.setattr(extractor, "resolve_schema", lambda name, module_id=None: schema)
    return schema


def _model(monkeypatch, payload: Dict[str, Any]) -> List[str]:
    prompts: List[str] = []

    def fake(prompt: str, *_a: Any, **_k: Any) -> str:
        prompts.append(prompt)
        return json.dumps(payload)

    monkeypatch.setattr(extractor, "generate_structured_json", fake)
    return prompts


def _child(testo, scadenza=None, scadenza_testo=None, responsabile=None, page=None) -> Dict[str, Any]:
    item: Dict[str, Any] = {"fields": {
        "testo": {"raw_value": testo}, "scadenza": {"raw_value": scadenza},
        "scadenza_testo": {"raw_value": scadenza_testo}, "responsabile": {"raw_value": responsabile}}}
    if page is not None:
        item["source_page"] = page
    return item


def _extract(monkeypatch, children: Any, **top: Any) -> Dict[str, Any]:
    rec = {"source_page": 1, "fields": {"numero": {"raw_value": "12"}}, **top}
    if children is not ...:
        rec["children"] = children
    _model(monkeypatch, {"records": [rec]})
    return extract_structured_data(PAGES, "permit", MODULE, source_document="a.pdf", source_document_id="doc-1")


# ----------------------------------------------------------------------------- prompt
def _legacy_prompt(schema: SchemaDef, pages: List[Dict[str, Any]], doc_name: str) -> str:
    """The prompt template exactly as it was before child sets existed (characterization)."""
    fields_spec = {n: f"{f.type} - {f.description}" for n, f in schema.fields.items()}
    corpus = "\n\n".join(
        f"--- [PAGINA {p.get('page_number', 1)}] ---\n{p['text'].strip()}"
        for p in pages if p.get("text", "").strip()
    )
    return f"""
TARGET EXTRACTION SCHEMA: '{schema.name.upper()}'
DESCRIPTION: {schema.description}
SOURCE DOCUMENT: {doc_name}

FIELDS TO EXTRACT:
{json.dumps(fields_spec, indent=2, ensure_ascii=False)}

MANDATORY RULES:
1. Identify every valid record matching this schema.
2. Put the exact textual value as found in the text into 'raw_value'. Copy dates and numbers EXACTLY as written; never reformat, convert or compute.
3. Set 'source_page' (integer) to the page where the record was found.
4. If a field is not present, set 'raw_value' to null.
5. Return a valid JSON object matching this structure:
{{
  "records": [
    {{"source_page": <integer>, "fields": {{"<field_name>": {{"raw_value": <string or null>}}}}}}
  ]
}}

DOCUMENT CONTEXT:
{corpus}
""".strip()


@pytest.mark.offline
def test_prompt_for_flat_schema_is_byte_identical():
    for name, module in (("fuel_expense", "fleet_fuel_expenses"), ("scadenziario", "iso_14001"),
                         ("energy_bill", "energy_utility")):
        schema = resolve_schema(name, module)
        assert schema.children == {}
        assert _build_prompt(schema, PAGES, "x.pdf") == _legacy_prompt(schema, PAGES, "x.pdf")


@pytest.mark.offline
def test_prompt_for_children_schema_describes_child_sets():
    prompt = _build_prompt(_permit_schema(), PAGES, "a.pdf")
    assert "CHILD RECORD SETS" in prompt and "prescrizioni" in prompt
    for name in ("testo", "scadenza_testo", "scadenza", "responsabile"):
        assert f'"{name}"' in prompt
    assert '"children"' in prompt
    assert "ONE entry per line item" in prompt
    assert prompt.index("FIELDS TO EXTRACT") < prompt.index("CHILD RECORD SETS") < prompt.index("MANDATORY RULES")


# ----------------------------------------------------------------------------- extraction
@pytest.mark.offline
def test_children_extracted_as_separate_records_with_keys(permit, monkeypatch):
    out = _extract(monkeypatch, {"prescrizioni": [
        _child("Installare il misuratore", "31/12/2026", "entro il 31/12/2026", "Ing. Rossi", page=4),
        _child("Inviare il piano", None, "entro 90 giorni dal rilascio", "Resp. ambiente", page=1),
    ]})
    rec = out["records"][0]
    kids = rec["children"]["prescrizioni"]
    assert [k["child_key"] for k in kids] == ["c1", "c2"]
    assert [k["source_page"] for k in kids] == [4, 1]
    first = kids[0]["fields"]
    assert first["testo"] == {"raw_value": "Installare il misuratore", "normalized_value": "Installare il misuratore",
                              "status": "EXTRACTED"}
    assert first["scadenza"]["normalized_value"] == "2026-12-31" and first["scadenza"]["status"] == "EXTRACTED"
    assert first["responsabile"]["normalized_value"] == "Ing. Rossi"
    Record.from_dict(rec)                                             # the domain model accepts the real output


@pytest.mark.offline
def test_child_relative_deadline_stays_text_and_date_missing(permit, monkeypatch):
    kid = _extract(monkeypatch, {"prescrizioni": [
        _child("Inviare il piano", None, "entro 90 giorni dal rilascio")]})["records"][0]["children"]["prescrizioni"][0]
    assert kid["fields"]["scadenza_testo"]["normalized_value"] == "entro 90 giorni dal rilascio"
    assert kid["fields"]["scadenza"] == {"raw_value": None, "normalized_value": None, "status": "MISSING"}


@pytest.mark.offline
def test_child_relative_phrase_in_the_date_field_is_uncertain_never_a_date(permit, monkeypatch):
    kid = _extract(monkeypatch, {"prescrizioni": [
        _child("Inviare il piano", "entro 90 giorni")]})["records"][0]["children"]["prescrizioni"][0]
    assert kid["fields"]["scadenza"]["status"] == "UNCERTAIN"
    assert kid["fields"]["scadenza"]["normalized_value"] is None
    assert kid["fields"]["scadenza"]["raw_value"] == "entro 90 giorni"


@pytest.mark.offline
def test_child_ambiguous_date_is_uncertain(permit, monkeypatch):
    kid = _extract(monkeypatch, {"prescrizioni": [_child("Verifica", "31/02/2026")]})["records"][0]["children"]["prescrizioni"][0]
    assert kid["fields"]["scadenza"]["status"] == "UNCERTAIN" and kid["fields"]["scadenza"]["normalized_value"] is None


@pytest.mark.offline
def test_all_empty_child_dropped_and_keys_stay_contiguous(permit, monkeypatch):
    kids = _extract(monkeypatch, {"prescrizioni": [
        _child("Prima"), _child(None), {"fields": {}}, "garbage", _child("null", None, "-"), _child("Seconda"),
    ]})["records"][0]["children"]["prescrizioni"]
    assert [(k["child_key"], k["fields"]["testo"]["normalized_value"]) for k in kids] == [("c1", "Prima"), ("c2", "Seconda")]


@pytest.mark.offline
def test_child_missing_required_warns_on_child_and_parent(permit, monkeypatch):
    rec = _extract(monkeypatch, {"prescrizioni": [_child(None, "31/12/2026", None, "Ing. Rossi")]})["records"][0]
    kid = rec["children"]["prescrizioni"][0]
    assert kid["warnings"] == ["missing_required:testo"]
    assert "missing_required:prescrizioni[c1].testo" in rec["warnings"]


@pytest.mark.offline
def test_model_without_children_gives_empty_sets_not_a_missing_key(permit, monkeypatch):
    for children in (..., None, {}, {"prescrizioni": None}, {"prescrizioni": "x"}, ["x"]):
        rec = _extract(monkeypatch, children)["records"][0]
        assert rec["children"] == {"prescrizioni": []}, children
    assert extract_structured_data([], "permit", MODULE)["records"] == []


@pytest.mark.offline
def test_unknown_child_set_and_unknown_child_field_are_ignored(permit, monkeypatch):
    rec = _extract(monkeypatch, {"altro": [_child("x")], "prescrizioni": [
        {"fields": {"testo": {"raw_value": "Ok"}, "inventato": {"raw_value": "y"}}}]})["records"][0]
    assert set(rec["children"]) == {"prescrizioni"}
    assert set(rec["children"]["prescrizioni"][0]["fields"]) == {"testo", "scadenza_testo", "scadenza", "responsabile"}


@pytest.mark.offline
def test_child_page_falls_back_to_the_record_page(permit, monkeypatch):
    kids = _extract(monkeypatch, {"prescrizioni": [_child("A", page="x"), _child("B", page=0)]},
                    source_page=3)["records"][0]["children"]["prescrizioni"]
    assert [k["source_page"] for k in kids] == [3, 3]


@pytest.mark.offline
def test_flat_schema_records_carry_no_children_key(monkeypatch):
    payload = {"records": [{"source_page": 1, "fields": {"targa": {"raw_value": "AB123CD"}}}]}
    _model(monkeypatch, payload)
    rec = extract_structured_data(PAGES, "fuel_expense", "fleet_fuel_expenses", source_document="a.pdf")["records"][0]
    assert "children" not in rec


@pytest.mark.offline
def test_finalize_children_recomputes_warnings_after_an_edit(permit):
    children = {"prescrizioni": [{"child_key": "c1", "source_page": 1, "warnings": [], "fields": {
        "testo": {"raw_value": None, "normalized_value": None, "status": "MISSING"},
        "scadenza": {"raw_value": "boh", "normalized_value": None, "status": "UNCERTAIN"}}}]}
    parent = finalize_children(permit, children)
    assert children["prescrizioni"][0]["warnings"] == ["missing_required:testo"]
    assert parent == ["missing_required:prescrizioni[c1].testo"]
    children["prescrizioni"][0]["fields"]["testo"] = {"raw_value": "x", "normalized_value": "x", "status": "EDITED"}
    assert finalize_children(permit, children) == [] and children["prescrizioni"][0]["warnings"] == []


@pytest.mark.offline
def test_normalize_children_never_mutates_its_input(permit):
    raw = {"prescrizioni": [_child("A", "31/12/2026")]}
    snapshot = json.dumps(raw, sort_keys=True)
    normalize_children(permit, raw, parent_page=1)
    assert json.dumps(raw, sort_keys=True) == snapshot


# ----------------------------------------------------------------------------- pipeline carries children untouched
@pytest.mark.offline
def test_children_survive_merge_result_and_batch(permit, monkeypatch):
    out = _extract(monkeypatch, {"prescrizioni": [_child("A", "31/12/2026")]})
    merged = merge_result(None, {**out, "records": out["records"]})
    assert merged["records"][0]["children"]["prescrizioni"][0]["child_key"] == "c1"
    again = merge_result(merged, {**out, "records": [{**out["records"][0], "source_page": 2}]})
    assert again["records"][0]["children"]["prescrizioni"][0]["fields"]["testo"]["normalized_value"] == "A"

    res = run_batch_extraction([("a.pdf", MODULE, "permit")], {"a.pdf": PAGES},
                               extract_fn=lambda *a, **k: out)
    assert res[(MODULE, "permit")]["records"][0]["children"]["prescrizioni"][0]["child_key"] == "c1"
