"""ExtractionRepository (SQLite): persisted ExtractionResult per (tenant, document, schema)."""
import json
import sqlite3
from typing import Any

import pytest

from app.database.database import create_user
from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.extraction import extractor
from app.storage.connection import connection
from app.storage.errors import NotFound
from app.storage.sqlite_documents import SqliteDocumentRepository
from app.storage.sqlite_extractions import SqliteExtractionRepository

SCHEMA = "sch_a"


@pytest.fixture
def docs():
    return SqliteDocumentRepository()


@pytest.fixture
def repo():
    return SqliteExtractionRepository()


@pytest.fixture
def user_id():
    return create_user()


def _record(doc_id: str, key: str = "p1-r1", **fields: FieldValue) -> Record:
    return Record(
        source_document="a.pdf", source_page=1, record_key=key, source_document_id=doc_id,
        fields=fields or {"litri": FieldValue("40,00", 40.0, FieldStatus.EXTRACTED)},
        warnings=("missing_required:targa",),
    )


def _result(doc_id: str, n: int = 2, schema: str = SCHEMA, **kw: Any) -> ExtractionResult:
    return ExtractionResult(schema=schema, module_id="mod_a",
                            records=tuple(_record(doc_id, f"p1-r{i + 1}") for i in range(n)), **kw)


def _new_doc(docs, user_id, tenant="t1"):
    return docs.add(user_id, "a.pdf", tenant_id=tenant).document_id


def _count(sql, params=()):
    with connection() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ----------------------------------------------------------------------------- round trip
@pytest.mark.offline
def test_save_load_roundtrip_equals_domain_to_dict(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    result = _result(doc_id, 3, errors={"bad.pdf": "model unavailable"}, processed_documents=("a.pdf",))
    repo.save_result(doc_id, result, tenant_id="t1")
    loaded = repo.load_result(doc_id, SCHEMA, tenant_id="t1")
    assert loaded is not None and loaded.to_dict() == result.to_dict()
    assert loaded.total_records == 3 and loaded.module_id == "mod_a"


@pytest.mark.offline
def test_record_order_is_preserved(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    result = _result(doc_id, 12)
    repo.save_result(doc_id, result, tenant_id="t1")
    loaded = repo.load_result(doc_id, SCHEMA, tenant_id="t1")
    assert [r.record_key for r in loaded.records] == [f"p1-r{i + 1}" for i in range(12)]


@pytest.mark.offline
@pytest.mark.parametrize("status", list(FieldStatus))
def test_all_five_statuses_roundtrip_unchanged(docs, repo, user_id, status):
    doc_id = _new_doc(docs, user_id)
    value = None if status in (FieldStatus.MISSING, FieldStatus.UNCERTAIN) else 12.5
    rec = _record(doc_id, f=FieldValue(None if value is None else "12,5", value, status))
    repo.save_result(doc_id, ExtractionResult(SCHEMA, "mod_a", (rec,)), tenant_id="t1")
    loaded = repo.load_result(doc_id, SCHEMA, tenant_id="t1")
    assert loaded.records[0].fields["f"].status is status
    assert loaded.records[0].to_dict() == rec.to_dict()


@pytest.mark.offline
def test_save_never_recomputes_or_changes_edited_or_calculated(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    rec = _record(
        doc_id,
        litri=FieldValue("40", 40.0, FieldStatus.EDITED),
        km=FieldValue("500", 500.0, FieldStatus.EXTRACTED),
        l_100km=FieldValue(None, 99.9, FieldStatus.CALCULATED),     # inconsistent on purpose: stored as given
    )
    repo.save_result(doc_id, ExtractionResult(SCHEMA, "mod_a", (rec,)), tenant_id="t1")
    loaded = repo.load_result(doc_id, SCHEMA, tenant_id="t1")
    assert loaded.records[0].to_dict() == rec.to_dict()
    assert loaded.records[0].fields["l_100km"].normalized_value == 99.9


@pytest.mark.offline
def test_real_extractor_output_roundtrips(docs, repo, user_id, monkeypatch):
    def fake_model(prompt, *_a, **_k):
        row = {"source_page": 1, "fields": {"targa": {"raw_value": "AB123CD"},
                                            "data_rifornimento": {"raw_value": "15/10/2024"},
                                            "litri": {"raw_value": "40,00"}, "importo_eur": {"raw_value": "80,00"},
                                            "chilometri": {"raw_value": "500"}}}
        bad = {"source_page": 1, "fields": {"targa": {"raw_value": "EF456GH"},
                                            "data_rifornimento": {"raw_value": "31/02/2024"},
                                            "litri": {"raw_value": "40,5"},
                                            "importo_eur": {"raw_value": "IVA 22% su 1.234,00"},
                                            "chilometri": {"raw_value": ""}}}
        return json.dumps({"records": [row, bad]})

    monkeypatch.setattr(extractor, "generate_structured_json", fake_model)
    doc_id = _new_doc(docs, user_id)
    produced = extractor.extract_structured_data(
        [{"page_number": 1, "text": "x"}], "fuel_expense", module_id="fleet_fuel_expenses",
        source_document="a.pdf", source_document_id=doc_id)
    result = ExtractionResult.from_dict(produced)
    repo.save_result(doc_id, result, tenant_id="t1")
    loaded = repo.load_result(doc_id, "fuel_expense", tenant_id="t1")
    assert loaded.to_dict() == produced
    statuses = {f.status for r in loaded.records for f in r.fields.values()}
    assert {FieldStatus.EXTRACTED, FieldStatus.CALCULATED, FieldStatus.UNCERTAIN, FieldStatus.MISSING} <= statuses


# ----------------------------------------------------------------------------- replace semantics
@pytest.mark.offline
def test_save_replaces_the_previous_set(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    repo.save_result(doc_id, _result(doc_id, 3), tenant_id="t1")
    repo.save_result(doc_id, _result(doc_id, 1), tenant_id="t1")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1").total_records == 1
    assert _count("SELECT COUNT(*) FROM extraction_records WHERE document_id = ?", (doc_id,)) == 1


@pytest.mark.offline
def test_save_rolls_back_to_the_old_set_when_the_write_fails(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    old = _result(doc_id, 3)
    repo.save_result(doc_id, old, tenant_id="t1")
    with connection() as conn:
        conn.executescript("CREATE TRIGGER fail_rec BEFORE INSERT ON extraction_records WHEN NEW.position = 1 "
                           "BEGIN SELECT RAISE(ABORT, 'disk full'); END;")
    with pytest.raises(sqlite3.DatabaseError, match="disk full"):
        repo.save_result(doc_id, _result(doc_id, 2), tenant_id="t1")
    with connection() as conn:
        conn.execute("DROP TRIGGER fail_rec")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1").to_dict() == old.to_dict()


@pytest.mark.offline
def test_schemas_of_one_document_are_independent(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    repo.save_result(doc_id, _result(doc_id, 1, schema="sch_b"), tenant_id="t1")
    repo.save_result(doc_id, _result(doc_id, 2, schema=SCHEMA), tenant_id="t1")
    assert repo.list_schemas(doc_id, tenant_id="t1") == [SCHEMA, "sch_b"]
    repo.save_result(doc_id, _result(doc_id, 3, schema=SCHEMA), tenant_id="t1")
    assert repo.load_result(doc_id, "sch_b", tenant_id="t1").total_records == 1


@pytest.mark.offline
def test_zero_records_saved_differs_from_never_saved(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1") is None
    repo.save_result(doc_id, ExtractionResult(SCHEMA, "mod_a", ()), tenant_id="t1")
    loaded = repo.load_result(doc_id, SCHEMA, tenant_id="t1")
    assert loaded is not None and loaded.total_records == 0


# ----------------------------------------------------------------------------- identity: never guess
@pytest.mark.offline
def test_save_rejects_a_record_without_source_document_id(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    rec = Record("a.pdf", 1, {"f": FieldValue("1", 1.0, FieldStatus.EXTRACTED)}, ())
    with pytest.raises(ValueError, match="source_document_id"):
        repo.save_result(doc_id, ExtractionResult(SCHEMA, "mod_a", (rec,)), tenant_id="t1")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1") is None


@pytest.mark.offline
def test_save_rejects_a_record_of_another_document_and_keeps_the_old_set(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    other_id = _new_doc(docs, user_id)
    old = _result(doc_id, 2)
    repo.save_result(doc_id, old, tenant_id="t1")
    mixed = ExtractionResult(SCHEMA, "mod_a", (_record(doc_id), _record(other_id, "p1-r2")))
    with pytest.raises(ValueError, match="source_document_id"):
        repo.save_result(doc_id, mixed, tenant_id="t1")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1").to_dict() == old.to_dict()


@pytest.mark.offline
def test_save_rejects_non_serialisable_values_and_keeps_the_old_set(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    old = _result(doc_id, 1)
    repo.save_result(doc_id, old, tenant_id="t1")
    nan = _record(doc_id, f=FieldValue("x", float("nan"), FieldStatus.CALCULATED))
    with pytest.raises(ValueError, match=r"records\[0\]"):
        repo.save_result(doc_id, ExtractionResult(SCHEMA, "mod_a", (nan,)), tenant_id="t1")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1").to_dict() == old.to_dict()


@pytest.mark.offline
def test_save_rejects_wrong_types_and_blank_schema(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    with pytest.raises(ValueError, match="ExtractionResult"):
        repo.save_result(doc_id, {"schema": SCHEMA, "records": []}, tenant_id="t1")
    with pytest.raises(ValueError, match="schema"):
        repo.save_result(doc_id, ExtractionResult("  ", "mod_a", ()), tenant_id="t1")


# ----------------------------------------------------------------------------- strict reads
@pytest.mark.offline
def test_load_a_corrupt_row_with_an_unknown_status_raises_naming_the_field(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    repo.save_result(doc_id, _result(doc_id, 1), tenant_id="t1")
    with connection() as conn:
        raw = conn.execute("SELECT id, record_json FROM extraction_records").fetchone()
        tampered = raw["record_json"].replace('"EXTRACTED"', '"MAYBE"')
        conn.execute("UPDATE extraction_records SET record_json = ? WHERE id = ?", (tampered, raw["id"]))
    with pytest.raises(ValueError, match="status"):
        repo.load_result(doc_id, SCHEMA, tenant_id="t1")


@pytest.mark.offline
def test_load_a_row_that_is_not_json_raises(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id)
    repo.save_result(doc_id, _result(doc_id, 1), tenant_id="t1")
    with connection() as conn:
        conn.execute("UPDATE extraction_records SET record_json = '{not json'")
    with pytest.raises(ValueError, match="extraction_records"):
        repo.load_result(doc_id, SCHEMA, tenant_id="t1")


# ----------------------------------------------------------------------------- tenancy and lifecycle
@pytest.mark.offline
def test_load_other_tenant_returns_none(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id, "t1")
    repo.save_result(doc_id, _result(doc_id), tenant_id="t1")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t2") is None
    assert repo.list_schemas(doc_id, tenant_id="t2") == []


@pytest.mark.offline
def test_save_for_unknown_other_tenant_or_removed_document_notfound(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id, "t1")
    with pytest.raises(NotFound):
        repo.save_result("missing", _result("missing"), tenant_id="t1")
    with pytest.raises(NotFound):
        repo.save_result(doc_id, _result(doc_id), tenant_id="t2")
    docs.mark_removed(doc_id, tenant_id="t1")
    with pytest.raises(NotFound):
        repo.save_result(doc_id, _result(doc_id), tenant_id="t1")
    assert _count("SELECT COUNT(*) FROM extraction_results") == 0


@pytest.mark.offline
def test_delete_for_document_is_scoped_to_the_tenant(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id, "t1")
    repo.save_result(doc_id, _result(doc_id), tenant_id="t1")
    repo.save_result(doc_id, _result(doc_id, schema="sch_b"), tenant_id="t1")
    assert repo.delete_for_document(doc_id, tenant_id="t2") == 0
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1") is not None
    assert repo.delete_for_document(doc_id, tenant_id="t1") == 2
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1") is None
    assert _count("SELECT COUNT(*) FROM extraction_records") == 0


@pytest.mark.offline
def test_removing_the_document_deletes_its_extraction_records(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id, "t1")
    other_id = _new_doc(docs, user_id, "t1")
    repo.save_result(doc_id, _result(doc_id), tenant_id="t1")
    repo.save_result(other_id, _result(other_id), tenant_id="t1")
    docs.mark_removed(doc_id, tenant_id="t1")
    assert repo.load_result(doc_id, SCHEMA, tenant_id="t1") is None
    assert repo.load_result(other_id, SCHEMA, tenant_id="t1") is not None
    assert _count("SELECT COUNT(*) FROM extraction_records WHERE document_id = ?", (doc_id,)) == 0


@pytest.mark.offline
def test_tenant_defaults_and_blank_tenant_rejected(docs, repo, user_id, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    doc_id = docs.add(user_id, "a.pdf").document_id
    repo.save_result(doc_id, _result(doc_id))
    assert repo.load_result(doc_id, SCHEMA) is not None
    with pytest.raises(ValueError, match="tenant_id"):
        repo.load_result(doc_id, SCHEMA, tenant_id="")


@pytest.mark.offline
def test_stored_rows_carry_the_tenant(docs, repo, user_id):
    doc_id = _new_doc(docs, user_id, "t1")
    repo.save_result(doc_id, _result(doc_id, 2), tenant_id="t1")
    assert _count("SELECT COUNT(*) FROM extraction_results WHERE tenant_id = 't1'") == 1
    assert _count("SELECT COUNT(*) FROM extraction_records WHERE tenant_id = 't1'") == 2
