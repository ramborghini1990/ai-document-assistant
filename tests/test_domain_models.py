"""
Prep Step 2: app/domain/models.py must mirror today's dict shapes exactly and change nothing else.

Two kinds of tests:
- unit tests of the models (round-trips, strict rejection of anything outside the contract);
- characterization tests that feed the models the output of the REAL producers
  (normalize_field, extract_structured_data, extract_for_documents, run_batch_extraction,
  merge_result, collect_payload, dataframe_to_records) so the models cannot drift from the code.
"""
import ast
import copy
import dataclasses
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
import pytest

from app.domain.models import ChildRecord, DocumentRef, ExtractionResult, FieldStatus, FieldValue, Record
from app.extraction import extractor
from app.extraction.extractor import normalize_field
from app.extraction.pipeline import collect_payload, merge_result, run_batch_extraction
from app.extraction.registry import resolve_schema
from app.extraction.review import dataframe_to_records, records_to_dataframe

MODULE, SCHEMA = "fleet_fuel_expenses", "fuel_expense"
MODELS_FILE = Path(__file__).resolve().parent.parent / "app" / "domain" / "models.py"


# ----------------------------------------------------------------------------- helpers
def _fuel_record(plate: str, date: str, litri: str, importo: str, km: str) -> Dict[str, Any]:
    return {"source_page": 1, "fields": {
        "targa": {"raw_value": plate},
        "data_rifornimento": {"raw_value": date},
        "litri": {"raw_value": litri},
        "importo_eur": {"raw_value": importo},
        "chilometri": {"raw_value": km},
    }}


def _fake_model_output(prompt: str, *_args: Any, **_kwargs: Any) -> str:
    """Record 1 is clean (so the calculators run); record 2 is ambiguous and incomplete."""
    if "bad.pdf" in prompt:
        raise RuntimeError("model unavailable")
    return json.dumps({"records": [
        _fuel_record("AB123CD", "15/10/2024", "40,00", "80,00", "500"),
        _fuel_record("EF456GH", "31/02/2024", "40,5", "IVA 22% su 1.234,00", ""),
    ]})


@pytest.fixture
def fake_model(monkeypatch):
    monkeypatch.setattr(extractor, "generate_structured_json", _fake_model_output)


def _pages() -> List[Dict[str, Any]]:
    return [{"page_number": 1, "text": "irrelevant: the model call is faked"}]


def _field(status: str = "EXTRACTED", raw: Any = "x", norm: Any = "x") -> Dict[str, Any]:
    return {"raw_value": raw, "normalized_value": norm, "status": status}


def _record_dict(**over: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"source_document": "a.pdf", "source_page": 1, "record_key": "p1-r1",
                            "fields": {"litri": _field("EXTRACTED", "40,00", 40.0)},
                            "warnings": ["missing_required:targa"]}
    base.update(over)
    return base


def _result_dict(**over: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"schema": SCHEMA, "module_id": MODULE, "total_records": 1,
                            "records": [_record_dict()]}
    base.update(over)
    return base


def _doc_entry(**over: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"id": "3f2c-uuid", "chunks": 3, "status": "Ready",
                            "pages": [{"page_number": 1, "text": "ciao", "is_scanned": False,
                                       "document_name": "a.pdf"}]}
    base.update(over)
    return base


# ----------------------------------------------------------------------------- FieldStatus
@pytest.mark.offline
def test_field_status_has_exactly_the_five_contract_members():
    # CLAUDE.md §5: a sixth status is an architecture change, so it must break this test.
    assert list(FieldStatus.__members__) == ["EXTRACTED", "EDITED", "CALCULATED", "UNCERTAIN", "MISSING"]
    assert all(s.value == s.name for s in FieldStatus)


@pytest.mark.offline
def test_field_status_is_a_str_and_serialises_as_plain_text():
    assert isinstance(FieldStatus.EXTRACTED, str)
    assert FieldStatus.EXTRACTED == "EXTRACTED"
    assert json.dumps({"s": FieldStatus.CALCULATED}) == '{"s": "CALCULATED"}'
    out = FieldValue(None, None, FieldStatus.MISSING).to_dict()["status"]
    assert type(out) is str and out == "MISSING"   # the enum itself never leaks into a dict


# ----------------------------------------------------------------------------- FieldValue
@pytest.mark.offline
@pytest.mark.parametrize("d", [
    _field("MISSING", None, None),
    _field("UNCERTAIN", "31/02/2024", None),
    _field("EXTRACTED", "Fiat Panda", "Fiat Panda"),
    _field("EXTRACTED", "40,5", 40.5),
    _field("EXTRACTED", "15/10/2024", "2024-10-15"),
    _field("EDITED", "41", 41.0),
    _field("CALCULATED", "2.0 €/l", 2.0),
])
def test_field_value_round_trips_every_status_shape(d):
    fv = FieldValue.from_dict(d)
    assert fv.status is FieldStatus(d["status"])
    assert fv.to_dict() == d


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["CONFIRMED", "extracted", "", "FieldStatus.EXTRACTED", None, 1])
def test_field_value_rejects_unknown_status(bad):
    with pytest.raises(ValueError, match="FieldValue.status"):
        FieldValue.from_dict(_field(bad))


@pytest.mark.offline
def test_field_value_rejects_missing_or_extra_keys():
    with pytest.raises(ValueError, match="FieldValue.status"):
        FieldValue.from_dict({"raw_value": None, "normalized_value": None})
    with pytest.raises(ValueError, match="FieldValue.confidence"):
        FieldValue.from_dict({**_field(), "confidence": 0.9})
    with pytest.raises(ValueError, match="FieldValue"):
        FieldValue.from_dict(["not", "a", "mapping"])  # type: ignore[arg-type]


@pytest.mark.offline
def test_field_value_rejects_values_it_would_have_to_guess_about():
    with pytest.raises(ValueError, match="FieldValue.raw_value"):
        FieldValue.from_dict(_field(raw=5))                   # raw_value is always the text as found
    with pytest.raises(ValueError, match="FieldValue.normalized_value"):
        FieldValue.from_dict(_field(norm=True))               # a bool is not a number
    with pytest.raises(ValueError, match="FieldValue.normalized_value"):
        FieldValue.from_dict(_field(norm=[1, 2]))


@pytest.mark.offline
def test_field_value_is_frozen():
    fv = FieldValue.from_dict(_field())
    with pytest.raises(dataclasses.FrozenInstanceError):
        fv.status = FieldStatus.EDITED  # type: ignore[misc]


# ----------------------------------------------------------------------------- Record
@pytest.mark.offline
def test_record_round_trips_with_and_without_record_key():
    with_key = _record_dict()
    assert Record.from_dict(with_key).to_dict() == with_key

    legacy = _record_dict()
    del legacy["record_key"]                                   # legacy / hand-added rows
    out = Record.from_dict(legacy).to_dict()
    assert out == legacy and "record_key" not in out           # no key is invented


@pytest.mark.offline
def test_record_source_document_id_round_trips_and_is_never_invented():
    with_id = _record_dict(source_document_id="3f2c9a54-7a1e-4d2b-9c0e-5b6f1a2d3e4f")
    assert Record.from_dict(with_id).to_dict() == with_id
    assert Record.from_dict(with_id).source_document_id == with_id["source_document_id"]

    legacy = _record_dict()                                     # extracted before Prep Step 3
    out = Record.from_dict(legacy).to_dict()
    assert out == legacy and "source_document_id" not in out    # no id is invented from the name


@pytest.mark.offline
def test_record_rejects_non_string_source_document_id():
    for bad in (7, ["x"], b"x"):
        with pytest.raises(ValueError, match="Record.source_document_id"):
            Record.from_dict(_record_dict(source_document_id=bad))


@pytest.mark.offline
def test_record_round_trips_none_source_page():
    d = _record_dict(source_page=None, source_document="manual")
    del d["record_key"]                                        # the shape dataframe_to_records gives a new row
    assert Record.from_dict(d).to_dict() == d


@pytest.mark.offline
def test_record_preserves_field_order_and_emits_plain_dicts():
    d = _record_dict(fields={"b": _field(), "a": _field("MISSING", None, None)})
    out = Record.from_dict(d).to_dict()
    assert list(out["fields"]) == ["b", "a"]
    assert type(out) is dict and type(out["fields"]) is dict and type(out["warnings"]) is list


@pytest.mark.offline
def test_record_is_an_immutable_copy_of_its_source():
    d = _record_dict()
    snapshot = copy.deepcopy(d)
    rec = Record.from_dict(d)
    d["fields"]["litri"]["status"] = "EDITED"
    d["fields"]["extra"] = _field()
    d["warnings"].append("later")
    assert rec.to_dict() == snapshot

    out = rec.to_dict()                                        # and the output is not an alias either
    out["fields"].clear()
    out["warnings"].append("x")
    assert rec.to_dict() == snapshot

    assert isinstance(rec.warnings, tuple)
    with pytest.raises(TypeError):
        rec.fields["x"] = FieldValue(None, None, FieldStatus.MISSING)  # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        rec.source_page = 2  # type: ignore[misc]


@pytest.mark.offline
def test_record_rejects_unknown_key_and_bad_field_status():
    with pytest.raises(ValueError, match="Record.page_ref"):
        Record.from_dict(_record_dict(page_ref=1))
    with pytest.raises(ValueError, match=r"Record.fields\['litri'\].*FieldValue.status"):
        Record.from_dict(_record_dict(fields={"litri": _field("CONFIRMED")}))
    with pytest.raises(ValueError, match="Record.warnings"):
        Record.from_dict(_record_dict(warnings="missing_required:targa"))   # a str is not a list of warnings
    with pytest.raises(ValueError, match="Record.source_page"):
        Record.from_dict(_record_dict(source_page="3"))                     # never coerce "3" -> 3
    broken = _record_dict()
    del broken["fields"]
    with pytest.raises(ValueError, match="Record.fields"):
        Record.from_dict(broken)


# ----------------------------------------------------------------------------- ExtractionResult
@pytest.mark.offline
def test_result_round_trips_optional_keys_only_when_present():
    base = _result_dict()
    assert ExtractionResult.from_dict(base).to_dict() == base
    with_errors = _result_dict(errors={"bad.pdf": "model unavailable"})
    assert ExtractionResult.from_dict(with_errors).to_dict() == with_errors
    full = _result_dict(errors={}, processed_documents=["a.pdf"])
    assert ExtractionResult.from_dict(full).to_dict() == full
    out = ExtractionResult.from_dict(base).to_dict()
    assert "errors" not in out and "processed_documents" not in out


@pytest.mark.offline
def test_result_allows_module_id_none_like_extract_for_documents_start():
    d = _result_dict(module_id=None, records=[], total_records=0, errors={})
    assert ExtractionResult.from_dict(d).to_dict() == d


@pytest.mark.offline
def test_result_total_records_is_derived_not_trusted():
    stale = _result_dict(total_records=99)
    out = ExtractionResult.from_dict(stale).to_dict()
    assert out["total_records"] == 1
    absent = _result_dict()
    del absent["total_records"]
    assert ExtractionResult.from_dict(absent).to_dict()["total_records"] == 1
    with pytest.raises(ValueError, match="ExtractionResult.total_records"):
        ExtractionResult.from_dict(_result_dict(total_records="1"))


@pytest.mark.offline
def test_result_rejects_unknown_key_and_malformed_parts():
    with pytest.raises(ValueError, match="ExtractionResult.pages"):
        ExtractionResult.from_dict(_result_dict(pages=[]))
    with pytest.raises(ValueError, match="ExtractionResult.records"):
        ExtractionResult.from_dict(_result_dict(records="nope"))
    with pytest.raises(ValueError, match=r"ExtractionResult.records\[0\]"):
        ExtractionResult.from_dict(_result_dict(records=[_record_dict(source_page="x")]))
    with pytest.raises(ValueError, match="ExtractionResult.errors"):
        ExtractionResult.from_dict(_result_dict(errors={"a.pdf": 500}))
    with pytest.raises(ValueError, match="ExtractionResult.processed_documents"):
        ExtractionResult.from_dict(_result_dict(processed_documents=[None]))


@pytest.mark.offline
def test_result_is_an_immutable_copy_of_its_source():
    d = _result_dict(errors={"bad.pdf": "x"}, processed_documents=["a.pdf"])
    snapshot = copy.deepcopy(d)
    res = ExtractionResult.from_dict(d)
    d["records"].clear()
    d["errors"]["other.pdf"] = "y"
    d["processed_documents"].append("z.pdf")
    assert res.to_dict() == snapshot
    assert isinstance(res.records, tuple)


# ----------------------------------------------------------------------------- DocumentRef
@pytest.mark.offline
def test_document_ref_round_trips_indexed_documents_entry():
    entry = _doc_entry()
    ref = DocumentRef.from_dict("a.pdf", entry)
    assert ref.name == "a.pdf" and ref.document_id == "3f2c-uuid"
    assert ref.to_dict() == entry                              # the name is the dict key, not part of the entry


@pytest.mark.offline
def test_document_ref_tenant_id_optional_and_omitted_when_none():
    assert "tenant_id" not in DocumentRef.from_dict("a.pdf", _doc_entry()).to_dict()
    tenanted = _doc_entry(tenant_id="acme")
    ref = DocumentRef.from_dict("a.pdf", tenanted)
    assert ref.tenant_id == "acme" and ref.to_dict() == tenanted


@pytest.mark.offline
def test_document_ref_is_an_immutable_copy_of_its_source():
    entry = _doc_entry()
    snapshot = copy.deepcopy(entry)
    ref = DocumentRef.from_dict("a.pdf", entry)
    entry["pages"][0]["text"] = "changed"
    entry["pages"].append({"page_number": 2})
    assert ref.to_dict() == snapshot
    with pytest.raises(dataclasses.FrozenInstanceError):
        ref.name = "b.pdf"  # type: ignore[misc]
    with pytest.raises(TypeError):
        ref.pages[0]["text"] = "nope"  # type: ignore[index]


@pytest.mark.offline
def test_document_ref_rejects_unknown_key_and_malformed_parts():
    with pytest.raises(ValueError, match="DocumentRef.size"):
        DocumentRef.from_dict("a.pdf", _doc_entry(size=1))
    with pytest.raises(ValueError, match="DocumentRef.name"):
        DocumentRef.from_dict("", _doc_entry())
    with pytest.raises(ValueError, match="DocumentRef.chunks"):
        DocumentRef.from_dict("a.pdf", _doc_entry(chunks="3"))
    with pytest.raises(ValueError, match="DocumentRef.pages"):
        DocumentRef.from_dict("a.pdf", _doc_entry(pages="text"))
    broken = _doc_entry()
    del broken["id"]
    with pytest.raises(ValueError, match="DocumentRef.id"):
        DocumentRef.from_dict("a.pdf", broken)


# ----------------------------------------------------------------------------- child records (ADR 0016)
def _child_dict(key: str = "c1", page: Any = 2) -> Dict[str, Any]:
    return {"child_key": key, "source_page": page, "warnings": [], "fields": {
        "testo": {"raw_value": "Invio piano", "normalized_value": "Invio piano", "status": "EXTRACTED"},
        "scadenza": {"raw_value": "entro 90 giorni", "normalized_value": None, "status": "UNCERTAIN"}}}


def _parent_dict(**extra: Any) -> Dict[str, Any]:
    return {"source_document": "a.pdf", "source_page": 1, "record_key": "p1-r1", "warnings": [],
            "fields": {"numero": {"raw_value": "1", "normalized_value": "1", "status": "EXTRACTED"}}, **extra}


@pytest.mark.offline
def test_record_without_children_round_trips_unchanged():
    d = _parent_dict()
    rec = Record.from_dict(d)
    assert dict(rec.children) == {}
    assert rec.to_dict() == d and "children" not in rec.to_dict()


@pytest.mark.offline
def test_record_with_children_round_trips_including_an_empty_set():
    d = _parent_dict(children={"prescrizioni": [_child_dict("c1"), _child_dict("c3", None)], "altre": []})
    rec = Record.from_dict(d)
    assert [c.child_key for c in rec.children["prescrizioni"]] == ["c1", "c3"]
    assert rec.children["prescrizioni"][0].fields["scadenza"].status is FieldStatus.UNCERTAIN
    assert rec.children["prescrizioni"][1].source_page is None
    assert rec.to_dict() == d
    assert Record.from_dict(rec.to_dict()) == rec


@pytest.mark.offline
@pytest.mark.parametrize("bad, where", [
    ({"prescrizioni": "x"}, "Record.children"),
    ({"prescrizioni": {"c1": 1}}, "Record.children"),
    ({"prescrizioni": ["x"]}, "ChildRecord"),
    ({"prescrizioni": [{**_child_dict(), "surprise": 1}]}, "ChildRecord.surprise: unknown key"),
    ({"prescrizioni": [{k: v for k, v in _child_dict().items() if k != "child_key"}]}, "ChildRecord.child_key: missing key"),
    ({"prescrizioni": [{**_child_dict(), "child_key": 7}]}, "ChildRecord.child_key"),
    ({"prescrizioni": [{**_child_dict(), "child_key": ""}]}, "ChildRecord.child_key"),
    ({"prescrizioni": [_child_dict("c1"), _child_dict("c1")]}, "duplicate child_key"),
    ({"": []}, "Record.children"),
])
def test_record_rejects_malformed_children(bad, where):
    with pytest.raises(ValueError, match=where):
        Record.from_dict(_parent_dict(children=bad))


@pytest.mark.offline
def test_child_rejects_unknown_status_and_non_mapping_fields():
    bad_status = _child_dict()
    bad_status["fields"]["testo"]["status"] = "GUESSED"
    with pytest.raises(ValueError, match="unknown status"):
        Record.from_dict(_parent_dict(children={"p": [bad_status]}))
    with pytest.raises(ValueError, match="ChildRecord.fields"):
        Record.from_dict(_parent_dict(children={"p": [{**_child_dict(), "fields": []}]}))


@pytest.mark.offline
def test_children_are_an_immutable_copy_of_their_source():
    d = _parent_dict(children={"p": [_child_dict()]})
    rec = Record.from_dict(d)
    d["children"]["p"].append(_child_dict("c9"))
    d["children"]["p"][0]["fields"]["testo"]["raw_value"] = "changed"
    assert len(rec.children["p"]) == 1 and rec.children["p"][0].fields["testo"].raw_value == "Invio piano"
    with pytest.raises(TypeError):
        rec.children["new"] = ()                                    # type: ignore[index]
    with pytest.raises(dataclasses.FrozenInstanceError):
        rec.children["p"][0].child_key = "x"                        # type: ignore[misc]
    assert isinstance(rec.children["p"], tuple)
    out = rec.to_dict()
    out["children"]["p"].clear()
    assert len(rec.children["p"]) == 1                              # to_dict hands out copies


@pytest.mark.offline
def test_child_record_can_be_built_directly():
    child = ChildRecord(child_key="c1", fields={"testo": FieldValue("x", "x", FieldStatus.EDITED)})
    assert child.source_page is None and child.warnings == ()
    assert child.to_dict() == {"child_key": "c1", "source_page": None,
                               "fields": {"testo": {"raw_value": "x", "normalized_value": "x", "status": "EDITED"}},
                               "warnings": []}


# ----------------------------------------------------------------------------- characterization: real producers
@pytest.mark.offline
@pytest.mark.parametrize("ftype,raw", [
    ("plate", "ab 123 cd"), ("plate", "EF456GH"),
    ("date", "15/10/2024"), ("date", "31/02/2024"), ("date", "not a date"),
    ("number", "40,5"), ("number", "IVA 22% su 1.234,00"), ("number", "abc"),
    ("string", "Fiat Panda"), ("string", None), ("string", "n/a"), ("string", ["a", "b"]),
])
def test_normalize_field_outputs_round_trip(ftype, raw):
    from app.extraction.registry import FieldDef
    for ok_status in ("EXTRACTED", "EDITED"):
        out = normalize_field(FieldDef("f", ftype, "F"), raw, ok_status=ok_status)
        fv = FieldValue.from_dict(out)
        assert fv.status is FieldStatus(out["status"])
        assert fv.to_dict() == out


@pytest.mark.offline
def test_normalize_field_ambiguity_maps_to_uncertain_never_a_guess():
    from app.extraction.registry import FieldDef
    out = normalize_field(FieldDef("f", "number", "F"), "IVA 22% su 1.234,00")
    assert FieldValue.from_dict(out).status is FieldStatus.UNCERTAIN
    assert out["normalized_value"] is None


@pytest.mark.offline
def test_extract_structured_data_output_round_trips(fake_model):
    res = extractor.extract_structured_data(_pages(), SCHEMA, module_id=MODULE, source_document="a.pdf")
    assert ExtractionResult.from_dict(res).to_dict() == res

    statuses = {f.status for r in ExtractionResult.from_dict(res).records for f in r.fields.values()}
    # the fake output exercises the whole non-trivial part of the contract
    assert {FieldStatus.EXTRACTED, FieldStatus.CALCULATED, FieldStatus.UNCERTAIN, FieldStatus.MISSING} <= statuses
    assert [r.record_key for r in ExtractionResult.from_dict(res).records] == ["p1-r1", "p1-r2"]


@pytest.mark.offline
def test_extract_structured_data_without_pages_round_trips():
    res = extractor.extract_structured_data([], SCHEMA, module_id=MODULE, source_document="a.pdf")
    assert ExtractionResult.from_dict(res).to_dict() == res


@pytest.mark.offline
def test_extract_for_documents_output_round_trips_including_errors(fake_model):
    res = extractor.extract_for_documents(
        {"a.pdf": _pages(), "bad.pdf": _pages()}, SCHEMA, module_id=MODULE)
    assert res["errors"] == {"bad.pdf": "model unavailable"}
    assert "processed_documents" not in res
    assert ExtractionResult.from_dict(res).to_dict() == res


@pytest.mark.offline
def test_batch_merge_and_payload_outputs_round_trip(fake_model):
    tasks = [("a.pdf", MODULE, SCHEMA), ("bad.pdf", MODULE, SCHEMA)]
    pages = {"a.pdf": _pages(), "bad.pdf": _pages()}
    batch = run_batch_extraction(tasks, pages, max_workers=1)
    (route, res), = batch.items()
    assert route == (MODULE, SCHEMA) and res["errors"] and res["processed_documents"] == ["a.pdf"]
    assert ExtractionResult.from_dict(res).to_dict() == res

    merged = merge_result(None, res)
    assert ExtractionResult.from_dict(merged).to_dict() == merged

    payload = collect_payload({MODULE: {SCHEMA: merged}}, {})
    got = payload[MODULE][SCHEMA]
    assert ExtractionResult.from_dict(got).to_dict() == got


@pytest.mark.offline
def test_review_output_round_trips_including_edited_and_manual_rows(fake_model):
    schema = resolve_schema(SCHEMA, MODULE)
    original = extractor.extract_structured_data(
        _pages(), SCHEMA, module_id=MODULE, source_document="a.pdf")["records"]
    df = records_to_dataframe(original, schema)
    df.loc[0, "litri"] = "42,00"                                # reviewer edit -> EDITED (+ recomputed fields)
    manual = {c: "" for c in df.columns}
    manual.update({"_rid": "", "source_document": "", "targa": "ZZ999ZZ"})
    df = pd.concat([df, pd.DataFrame([manual])], ignore_index=True)

    reviewed = dataframe_to_records(df, original, schema)
    assert len(reviewed) == 3
    assert reviewed[0]["fields"]["litri"]["status"] == "EDITED"
    assert reviewed[2]["source_page"] is None and "record_key" not in reviewed[2]

    for rec in reviewed:
        assert Record.from_dict(rec).to_dict() == rec
    edited = Record.from_dict(reviewed[0])
    assert edited.fields["litri"].status is FieldStatus.EDITED
    assert edited.fields["costo_per_litro"].status is FieldStatus.CALCULATED


@pytest.mark.offline
def test_indexed_documents_entry_shape_matches_the_ui_producer():
    # services.ingestion.list_workspace is the producer of the workspace entries (it replaced the dict built by
    # streamlit_app.process_single_document): it must build the typed model with exactly these fields.
    src = (Path(__file__).resolve().parent.parent / "app" / "services" / "ingestion.py").read_text(encoding="utf-8")
    call = next(n for n in ast.walk(ast.parse(src))
                if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "DocumentRef")
    assert {kw.arg for kw in call.keywords} == {"document_id", "name", "chunks", "pages", "status"}
    assert set(DocumentRef(document_id="x", name="n", chunks=0, pages=(), status="Ready").to_dict()) \
        == {"id", "chunks", "pages", "status"}


# ----------------------------------------------------------------------------- layering
@pytest.mark.offline
def test_domain_models_imports_only_stdlib():
    assert MODELS_FILE.exists()
    tree = ast.parse(MODELS_FILE.read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative imports would reach into app/"
            roots.add((node.module or "").split(".")[0])
    outside = {r for r in roots if r not in sys.stdlib_module_names}
    assert not outside, f"app/domain must be pure stdlib, found: {sorted(outside)}"
