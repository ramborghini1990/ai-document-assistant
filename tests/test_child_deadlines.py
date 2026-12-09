"""One deadline per child record (ADR 0016): deterministic UUID5 ids, disjoint key spaces, never a guessed date."""
import uuid
from typing import Any, Dict, List, Optional

import pytest

from app.alerts import deadlines
from app.alerts.deadlines import (
    NAMESPACE_DEADLINE,
    extract_deadlines_from_records,
    make_child_deadline_id,
    make_deadline_id,
    make_record_deadline_id,
)
from app.extraction.registry import SchemaDef, _parse_schema

MODULE, SCHEMA = "iso_14001", "permit"


def _schema() -> SchemaDef:
    return _parse_schema(MODULE, SCHEMA, {
        "label": "Permit",
        "fields": {"numero": {"type": "string", "label": "N"},
                   "data_scadenza": {"type": "date", "label": "Scadenza atto",
                                     "alert": {"thresholds_days": [90], "label_fields": ["numero"]}}},
        "children": {"prescrizioni": {"label": "Prescrizioni", "fields": {
            "testo": {"type": "string", "label": "Testo"},
            "scadenza_testo": {"type": "string", "label": "Termine"},
            "scadenza": {"type": "date", "label": "Scadenza",
                         "alert": {"thresholds_days": [60, 30], "label_fields": ["testo", "responsabile"]}},
            "responsabile": {"type": "string", "label": "Responsabile"}}}},
    }, "t.json")


@pytest.fixture(autouse=True)
def _permit(monkeypatch):
    schema = _schema()
    monkeypatch.setattr(deadlines, "resolve_schema", lambda name, module_id=None: schema)


def _f(value: Optional[str], status: str = "EXTRACTED", norm: Any = ...) -> Dict[str, Any]:
    return {"raw_value": value, "normalized_value": value if norm is ... else norm, "status": status}


def _child(key: str, testo: str, due: Optional[str], resp: Optional[str] = "Ing. Rossi", page: int = 4,
           status: str = "EXTRACTED") -> Dict[str, Any]:
    return {"child_key": key, "source_page": page, "warnings": [], "fields": {
        "testo": _f(testo), "scadenza_testo": _f("as written"),
        "scadenza": _f(due, status) if due else {"raw_value": None, "normalized_value": None, "status": "MISSING"},
        "responsabile": _f(resp)}}


def _record(children: List[Dict[str, Any]], **over: Any) -> Dict[str, Any]:
    rec: Dict[str, Any] = {
        "source_document": "a.pdf", "source_document_id": "doc-1", "source_page": 1, "record_key": "p1-r1",
        "fields": {"numero": _f("12"), "data_scadenza": _f(None, "MISSING")},
        "children": {"prescrizioni": children}}
    rec.update(over)
    return rec


def _run(rec: Dict[str, Any]) -> List[Dict[str, Any]]:
    return extract_deadlines_from_records(MODULE, SCHEMA, [rec])


# ----------------------------------------------------------------------------- ids
@pytest.mark.offline
def test_child_deadline_id_deterministic_and_uuid5():
    a = make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")
    assert a == make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")
    assert a == str(uuid.uuid5(NAMESPACE_DEADLINE, "ckd|iso_14001|permit|doc-1|p1-r1|prescrizioni|c1|scadenza"))
    assert a != make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c2", "scadenza", "doc-1")
    assert a != make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r2", "prescrizioni", "c1", "scadenza", "doc-1")
    assert a != make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-2")


@pytest.mark.offline
def test_child_deadline_id_ignores_display_name_when_the_upload_id_is_known():
    one = make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")
    two = make_child_deadline_id(MODULE, SCHEMA, "renamed.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")
    assert one == two
    legacy = make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza")
    assert legacy != make_child_deadline_id(MODULE, SCHEMA, "b.pdf", "p1-r1", "prescrizioni", "c1", "scadenza")


@pytest.mark.offline
def test_child_deadline_id_spaces_disjoint_from_record_and_legacy():
    child = make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")
    others = {
        make_record_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni.scadenza", "doc-1"),
        make_record_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni.scadenza"),
        make_deadline_id(MODULE, SCHEMA, "a.pdf", 1, "prescrizioni.scadenza", "x", "doc-1"),
        make_deadline_id(MODULE, SCHEMA, "a.pdf", 1, "prescrizioni.scadenza", "x"),
    }
    assert child not in others


# ----------------------------------------------------------------------------- extraction of child deadlines
@pytest.mark.offline
def test_one_deadline_per_child_with_its_own_page_and_label():
    out = _run(_record([_child("c1", "Installare il misuratore", "2026-12-31", "Ing. Rossi", page=4),
                        _child("c2", "Inviare il piano", "2027-03-01", None, page=2)]))
    assert [d["field_name"] for d in out] == ["prescrizioni.scadenza"] * 2
    assert [d["due_date"] for d in out] == ["2026-12-31", "2027-03-01"]
    assert [d["source_page"] for d in out] == [4, 2]
    assert out[0]["description"] == "Installare il misuratore — Ing. Rossi"
    assert out[1]["description"] == "Inviare il piano"
    assert out[0]["thresholds"] == [60, 30]
    assert all(d["source_document_id"] == "doc-1" and d["source_document"] == "a.pdf" for d in out)
    assert {d["child_key"] for d in out} == {"c1", "c2"} and {d["child_set"] for d in out} == {"prescrizioni"}
    assert out[0]["id"] == make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")


@pytest.mark.offline
def test_two_children_with_the_same_text_get_distinct_ids():
    out = _run(_record([_child("c1", "Stessa", "2026-12-31"), _child("c2", "Stessa", "2026-12-31")]))
    assert len(out) == 2 and len({d["id"] for d in out}) == 2


@pytest.mark.offline
def test_child_deadline_id_is_stable_across_label_and_date_edits():
    before = _run(_record([_child("c1", "Testo vecchio", "2026-12-31", "Rossi")]))[0]["id"]
    after = _run(_record([_child("c1", "Testo corretto", "2027-06-30", "Bianchi", status="EDITED")]))[0]["id"]
    assert before == after


@pytest.mark.offline
def test_child_deadline_requires_a_valid_iso_date_and_a_trusted_status():
    kids = [
        _child("c1", "no date", None),                                           # MISSING (relative deadline)
        _child("c2", "uncertain", "boh", status="UNCERTAIN"),
        _child("c3", "text is not a date", "entro 90 giorni"),                    # EXTRACTED but not ISO
        _child("c4", "ok", "2026-12-31"),
    ]
    kids[1]["fields"]["scadenza"]["normalized_value"] = None
    kids[2]["fields"]["scadenza"]["normalized_value"] = "entro 90 giorni"
    out = _run(_record(kids))
    assert [d["child_key"] for d in out] == ["c4"]


@pytest.mark.offline
def test_child_deadline_for_a_record_without_record_key_uses_the_legacy_key_space():
    out = _run(_record([_child("c1", "A", "2026-12-31"), _child("c2", "A", "2026-12-31")], record_key=None))
    assert len(out) == 2 and len({d["id"] for d in out}) == 2                    # child_key keeps them apart
    assert out[0]["id"] != make_child_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "prescrizioni", "c1", "scadenza", "doc-1")
    again = _run(_record([_child("c1", "A", "2026-12-31"), _child("c2", "A", "2026-12-31")], record_key=None))
    assert [d["id"] for d in again] == [d["id"] for d in out]


@pytest.mark.offline
def test_child_deadline_without_upload_id_has_no_document_id():
    out = _run(_record([_child("c1", "A", "2026-12-31")], source_document_id=None))
    assert "source_document_id" not in out[0]


@pytest.mark.offline
def test_child_without_a_child_key_is_skipped_never_given_a_guessed_one():
    kid = _child("c1", "A", "2026-12-31")
    del kid["child_key"]
    assert _run(_record([kid])) == []


@pytest.mark.offline
def test_parent_and_child_deadlines_coexist_and_flat_records_are_unchanged():
    rec = _record([_child("c1", "A", "2026-12-31")])
    rec["fields"]["data_scadenza"] = _f("2027-01-15")
    out = _run(rec)
    assert [d["field_name"] for d in out] == ["data_scadenza", "prescrizioni.scadenza"]
    assert out[0]["id"] == make_record_deadline_id(MODULE, SCHEMA, "a.pdf", "p1-r1", "data_scadenza", "doc-1")
    assert "child_key" not in out[0]
    flat = _record([])
    flat.pop("children")
    flat["fields"]["data_scadenza"] = _f("2027-01-15")
    assert [d["field_name"] for d in _run(flat)] == ["data_scadenza"]


@pytest.mark.offline
def test_record_with_garbage_children_yields_only_the_parent_deadlines():
    rec = _record([])
    for bad in ("x", ["x"], {"prescrizioni": "x"}, {"prescrizioni": ["x", 3]}, {"altro": [_child("c1", "A", "2026-12-31")]}):
        rec["children"] = bad
        assert _run(rec) == []
