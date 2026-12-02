"""Prep Step 3: records, deadlines and the alerts store are keyed by `document_id` when present.

Two users uploading a file with the same name must never overwrite or deactivate each other's data.
Records without a `source_document_id` (extracted before this step, rows added by hand) keep their
exact legacy deadline ids: no backfill by name, because the name is the ambiguity.
"""
import json

import pytest

from app.alerts.deadlines import extract_deadlines_from_records, make_deadline_id, make_record_deadline_id
from app.alerts.store import (
    deactivate_deadlines_for_document,
    deactivate_missing_deadlines,
    ensure_alert_tables,
    get_active_deadlines,
    get_connection,
    is_alert_already_sent,
    log_alert_result,
    upsert_deadline,
)
from app.extraction import extractor
from app.extraction.pipeline import run_batch_extraction, sync_deadlines_to_db
from app.extraction.registry import resolve_schema
from app.extraction.review import dataframe_to_records, records_to_dataframe

MODULE, SCHEMA, DOC = "iso_14001", "personnel_training", "attestati.pdf"
ID_A, ID_B = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
PAGES = [{"page_number": 1, "text": "irrelevant: the model call is faked"}]


def _legacy_record(record_key=None, page=2):
    rec = {
        "source_document": DOC, "source_page": page,
        "fields": {
            "nominativo_dipendente": {"normalized_value": "Mario Rossi", "status": "EXTRACTED"},
            "corso_descrizione": {"normalized_value": "Primo Soccorso", "status": "EXTRACTED"},
            "data_scadenza_rinnovo": {"normalized_value": "2027-01-31", "status": "EXTRACTED"},
        },
    }
    if record_key:
        rec["record_key"] = record_key
    return rec


def _rec(document_id=None, *, doc=DOC, due="2027-01-31", key="p1-r1", name="Mario Rossi"):
    rec = {
        "source_document": doc, "source_page": 1, "record_key": key,
        "fields": {
            "nominativo_dipendente": {"normalized_value": name, "status": "EXTRACTED"},
            "corso_descrizione": {"normalized_value": "Primo Soccorso", "status": "EXTRACTED"},
            "data_scadenza_rinnovo": {"normalized_value": due, "status": "EXTRACTED"},
        },
        "warnings": [],
    }
    if document_id:
        rec["source_document_id"] = document_id
    return rec


def _payload(*records):
    return {MODULE: {SCHEMA: {"records": list(records)}}}


# ----------------------------------------------------------------------------- legacy pins
@pytest.mark.offline
def test_legacy_record_key_deadline_id_is_pinned():
    expected = "4e8831c9-f2bb-58a9-8980-162fdda60d72"       # captured from the code before Step 3
    assert make_record_deadline_id(MODULE, SCHEMA, DOC, "p1-r1", "data_scadenza_rinnovo") == expected
    (d,) = extract_deadlines_from_records(MODULE, SCHEMA, [_legacy_record("p1-r1", page=1)])
    assert d["id"] == expected


@pytest.mark.offline
def test_legacy_no_record_key_deadline_id_is_pinned():
    expected = "b0c46bd7-9d85-5e16-9b9a-6c5d65b038dc"       # captured from the code before Step 3
    desc = "Mario Rossi — Primo Soccorso"
    assert make_deadline_id(MODULE, SCHEMA, DOC, 2, "data_scadenza_rinnovo", desc) == expected
    (d,) = extract_deadlines_from_records(MODULE, SCHEMA, [_legacy_record()])
    assert d["id"] == expected and "source_document_id" not in d


# ----------------------------------------------------------------------------- deadline ids
@pytest.mark.offline
@pytest.mark.parametrize("with_key", [True, False])
def test_same_filename_different_document_id_gives_different_deadline_ids(with_key):
    def one(document_id):
        rec = _rec(document_id, key="p1-r1" if with_key else None)
        return extract_deadlines_from_records(MODULE, SCHEMA, [rec])[0]["id"]

    legacy, a, b = one(None), one(ID_A), one(ID_B)
    assert len({legacy, a, b}) == 3                       # name-only, upload A and upload B never share an id


@pytest.mark.offline
def test_display_name_is_not_part_of_deadline_id_when_document_id_present():
    one = extract_deadlines_from_records(MODULE, SCHEMA, [_rec(ID_A, doc="attestati.pdf")])[0]
    renamed = extract_deadlines_from_records(MODULE, SCHEMA, [_rec(ID_A, doc="attestati (1).pdf")])[0]
    assert one["id"] == renamed["id"]
    assert renamed["source_document"] == "attestati (1).pdf"        # the name is still reported for display


@pytest.mark.offline
def test_deadline_dict_carries_source_document_id_only_when_present():
    (with_id,) = extract_deadlines_from_records(MODULE, SCHEMA, [_rec(ID_A)])
    (legacy,) = extract_deadlines_from_records(MODULE, SCHEMA, [_rec()])
    assert with_id["source_document_id"] == ID_A and "source_document_id" not in legacy


@pytest.mark.offline
@pytest.mark.parametrize("blank", ["", "   ", None])
def test_blank_record_document_id_is_not_used_as_identity(blank):
    rec = _rec()
    rec["source_document_id"] = blank
    (d,) = extract_deadlines_from_records(MODULE, SCHEMA, [rec])
    assert d["id"] == make_record_deadline_id(MODULE, SCHEMA, DOC, "p1-r1", "data_scadenza_rinnovo")
    assert "source_document_id" not in d


# ----------------------------------------------------------------------------- extraction + review
def _fake_model_output(*_args, **_kwargs) -> str:
    rec = {"source_page": 1, "fields": {
        "nominativo_dipendente": {"raw_value": "Mario Rossi"},
        "corso_descrizione": {"raw_value": "Corso Carrellisti"},
        "data_emissione": {"raw_value": "15/10/2021"},
        "data_scadenza_rinnovo": {"raw_value": "15/10/2026"},
    }}
    return json.dumps({"records": [rec]})


@pytest.mark.offline
def test_extraction_stamps_source_document_id_only_when_given(monkeypatch):
    monkeypatch.setattr(extractor, "generate_structured_json", _fake_model_output)
    with_id = extractor.extract_structured_data(PAGES, SCHEMA, module_id=MODULE, source_document=DOC,
                                                source_document_id=ID_A)["records"]
    legacy = extractor.extract_structured_data(PAGES, SCHEMA, module_id=MODULE, source_document=DOC)["records"]
    assert [r["source_document_id"] for r in with_id] == [ID_A] and with_id[0]["source_document"] == DOC
    assert "source_document_id" not in legacy[0]


@pytest.mark.offline
def test_extraction_rejects_blank_source_document_id(monkeypatch):
    monkeypatch.setattr(extractor, "generate_structured_json", lambda *a, **k: pytest.fail("no model call"))
    with pytest.raises(ValueError, match="source_document_id"):
        extractor.extract_structured_data(PAGES, SCHEMA, module_id=MODULE, source_document=DOC,
                                          source_document_id=" ")


@pytest.mark.offline
def test_extract_for_documents_passes_document_ids_and_requires_every_one(monkeypatch):
    monkeypatch.setattr(extractor, "generate_structured_json", _fake_model_output)
    res = extractor.extract_for_documents({"a.pdf": PAGES, "b.pdf": PAGES}, SCHEMA, module_id=MODULE,
                                          document_ids={"a.pdf": ID_A, "b.pdf": ID_B})
    assert {r["source_document"]: r["source_document_id"] for r in res["records"]} == {"a.pdf": ID_A, "b.pdf": ID_B}
    with pytest.raises(ValueError, match="b.pdf"):
        extractor.extract_for_documents({"a.pdf": PAGES, "b.pdf": PAGES}, SCHEMA, module_id=MODULE,
                                        document_ids={"a.pdf": ID_A})


def _recording_extract(calls):
    def fake(pages, schema, module_id=None, source_document="", **kwargs):
        calls.append((source_document, kwargs))
        return {"records": []}
    return fake


@pytest.mark.offline
def test_batch_extraction_passes_doc_id_to_extract_fn():
    calls = []
    tasks = [("a.pdf", MODULE, SCHEMA), ("b.pdf", MODULE, SCHEMA)]
    run_batch_extraction(tasks, {"a.pdf": PAGES, "b.pdf": PAGES}, max_workers=1,
                         extract_fn=_recording_extract(calls), doc_ids={"a.pdf": ID_A, "b.pdf": ID_B})
    assert sorted(calls, key=lambda c: c[0]) == [("a.pdf", {"source_document_id": ID_A}),
                                                  ("b.pdf", {"source_document_id": ID_B})]


@pytest.mark.offline
def test_batch_extraction_without_doc_ids_calls_legacy_signature():
    def legacy_fn(pages, schema, module_id=None, source_document=""):    # no **kwargs: must not receive the new one
        return {"records": []}

    res = run_batch_extraction([("a.pdf", MODULE, SCHEMA)], {"a.pdf": PAGES}, extract_fn=legacy_fn)
    assert res[(MODULE, SCHEMA)]["processed_documents"] == ["a.pdf"] and not res[(MODULE, SCHEMA)]["errors"]


@pytest.mark.offline
def test_batch_extraction_with_doc_ids_missing_a_document_raises_before_any_call():
    calls = []
    tasks = [("a.pdf", MODULE, SCHEMA), ("b.pdf", MODULE, SCHEMA)]
    with pytest.raises(ValueError, match="b.pdf"):
        run_batch_extraction(tasks, {"a.pdf": PAGES, "b.pdf": PAGES}, extract_fn=_recording_extract(calls),
                             doc_ids={"a.pdf": ID_A})
    assert calls == []


@pytest.mark.offline
def test_review_edit_preserves_source_document_id_and_deadline_id():
    rec = _rec(ID_A)
    before = extract_deadlines_from_records(MODULE, SCHEMA, [rec])
    schema = resolve_schema(SCHEMA, MODULE)
    df = records_to_dataframe([rec], schema)
    df.loc[0, "nominativo_dipendente"] = "Mario Rossi Jr"
    (reviewed,) = dataframe_to_records(df, [rec], schema)
    assert reviewed["fields"]["nominativo_dipendente"]["status"] == "EDITED"
    assert reviewed["source_document_id"] == ID_A
    after = extract_deadlines_from_records(MODULE, SCHEMA, [reviewed])
    assert [d["id"] for d in after] == [d["id"] for d in before]


@pytest.mark.offline
def test_review_row_added_by_hand_has_no_document_id():
    rec = _rec(ID_A)
    schema = resolve_schema(SCHEMA, MODULE)
    df = records_to_dataframe([rec], schema)
    df.loc[1] = df.loc[0]
    df.loc[1, "_rid"] = ""                                   # no original behind it
    df.loc[1, "source_document"] = ""
    reviewed = dataframe_to_records(df, [rec], schema)
    assert reviewed[0]["source_document_id"] == ID_A
    assert reviewed[1]["source_document"] == "manual" and "source_document_id" not in reviewed[1]


def _grid_with_hand_row(originals, hand_name, due=None):
    """records -> grid -> one extra row typed by hand (no `_rid`) that names `hand_name` -> records."""
    schema = resolve_schema(SCHEMA, MODULE)
    df = records_to_dataframe(originals, schema)
    df.loc[len(df)] = df.loc[0]
    df.loc[len(df) - 1, "_rid"] = ""
    df.loc[len(df) - 1, "source_document"] = hand_name
    if due:
        df.loc[len(df) - 1, "data_scadenza_rinnovo"] = due
    return dataframe_to_records(df, originals, schema)


@pytest.mark.offline
def test_review_row_named_after_a_session_document_inherits_its_id_and_is_deactivated_on_removal():
    original = _rec(ID_A)
    reviewed = _grid_with_hand_row([original], DOC, due="30/06/2027")
    assert reviewed[0]["source_document_id"] == ID_A and reviewed[1]["source_document_id"] == ID_A
    assert "record_key" not in reviewed[1]                   # it is still a hand row, only its upload is known

    assert sync_deadlines_to_db(_payload(*reviewed), [DOC], active_doc_ids=[ID_A]) == 2
    assert sorted(d["due_date"] for d in get_active_deadlines()) == ["2027-01-31", "2027-06-30"]
    assert {d["source_document_id"] for d in get_active_deadlines()} == {ID_A}

    deactivate_deadlines_for_document(DOC, document_id=ID_A)     # what removing the document does
    assert get_active_deadlines() == []                         # the hand row's deadline does not linger


@pytest.mark.offline
@pytest.mark.parametrize("originals, hand_name", [
    pytest.param([_rec(ID_A)], "altro.pdf", id="name-matches-no-record"),
    pytest.param([_rec()], DOC, id="name-matches-only-a-legacy-record-without-id"),
    pytest.param([_rec(ID_A), _rec(ID_B, key="p1-r2")], DOC, id="name-matches-two-different-ids"),
    pytest.param([_rec(ID_A), _rec(None, key="p1-r2")], DOC, id="name-matches-an-id-and-a-legacy-record"),
])
def test_review_hand_row_never_guesses_a_document_id(originals, hand_name):
    reviewed = _grid_with_hand_row(originals, hand_name)
    assert "source_document_id" not in reviewed[-1]
    assert [r.get("source_document_id") for r in reviewed[:-1]] == [o.get("source_document_id") for o in originals]


# ----------------------------------------------------------------------------- alerts store
@pytest.mark.offline
def test_ensure_alert_tables_migrates_legacy_table_keeps_rows_and_is_idempotent():
    with get_connection() as conn:
        conn.execute("DROP TABLE deadlines")
        conn.execute("""CREATE TABLE deadlines (
            id TEXT PRIMARY KEY, module_id TEXT NOT NULL, schema_name TEXT NOT NULL, field_name TEXT NOT NULL,
            description TEXT NOT NULL, due_date TEXT NOT NULL, thresholds TEXT NOT NULL, source_document TEXT,
            source_page INTEGER, active INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        conn.execute("INSERT INTO deadlines (id, module_id, schema_name, field_name, description, due_date, thresholds,"
                     " source_document, source_page) VALUES ('old', 'm', 's', 'f', 'Vecchia', '2026-12-01', '[30]', 'a.pdf', 1)")
    ensure_alert_tables()
    ensure_alert_tables()                                    # idempotent
    (row,) = get_active_deadlines()
    assert row["id"] == "old" and row["source_document"] == "a.pdf" and row["source_document_id"] is None


@pytest.mark.offline
def test_upsert_deadline_legacy_call_leaves_document_id_null_and_new_call_stores_it():
    upsert_deadline("d1", "m", "s", "f", "legacy", "2026-12-01", [30], "a.pdf", 1)
    upsert_deadline("d2", "m", "s", "f", "new", "2026-12-01", [30], "a.pdf", 1, source_document_id=ID_A)
    by_id = {d["id"]: d for d in get_active_deadlines()}
    assert by_id["d1"]["source_document_id"] is None and by_id["d2"]["source_document_id"] == ID_A


def _two_same_name_uploads_plus_legacy():
    upsert_deadline("legacy", "m", "s", "f", "legacy row", "2026-12-01", [30], "fattura.pdf", 1)
    upsert_deadline("a1", "m", "s", "f", "A", "2026-12-01", [30], "fattura.pdf", 1, source_document_id=ID_A)
    upsert_deadline("b1", "m", "s", "f", "B", "2026-12-01", [30], "fattura.pdf", 1, source_document_id=ID_B)


def _active_ids():
    return sorted(d["id"] for d in get_active_deadlines())


@pytest.mark.offline
def test_deactivate_for_document_by_id_leaves_same_name_other_document_active():
    _two_same_name_uploads_plus_legacy()
    assert deactivate_deadlines_for_document("fattura.pdf", document_id=ID_A) == 1
    assert _active_ids() == ["b1", "legacy"]                 # same name, other upload and legacy row untouched


@pytest.mark.offline
def test_deactivate_for_document_by_name_unchanged():
    upsert_deadline("d1", "m", "s", "f", "x", "2026-12-01", [30], "a.pdf", 1)
    upsert_deadline("d2", "m", "s", "f", "y", "2026-12-01", [30], "z.pdf", 1)
    assert deactivate_deadlines_for_document("a.pdf") == 1 and _active_ids() == ["d2"]


@pytest.mark.offline
@pytest.mark.parametrize("kwargs", [{}, {"document_id": ""}, {"document_id": " "}])
def test_deactivate_for_document_requires_a_real_name_or_document_id(kwargs):
    _two_same_name_uploads_plus_legacy()
    with pytest.raises(ValueError, match="source_document or document_id"):
        deactivate_deadlines_for_document(**kwargs)
    assert _active_ids() == ["a1", "b1", "legacy"]


@pytest.mark.offline
def test_deactivate_missing_scoped_by_document_ids_ignores_same_name_and_legacy_null_rows():
    _two_same_name_uploads_plus_legacy()
    n = deactivate_missing_deadlines(set(), ["fattura.pdf"], document_ids=[ID_A])
    assert n == 1 and _active_ids() == ["b1", "legacy"]
    # keep_ids still protects the live deadlines of the scoped document
    assert deactivate_missing_deadlines({"b1"}, ["fattura.pdf"], document_ids=[ID_B]) == 0
    assert _active_ids() == ["b1", "legacy"]


@pytest.mark.offline
def test_deactivate_missing_with_empty_document_ids_never_widens_to_names():
    _two_same_name_uploads_plus_legacy()
    assert deactivate_missing_deadlines(set(), ["fattura.pdf"], document_ids=[]) == 0
    assert _active_ids() == ["a1", "b1", "legacy"]


@pytest.mark.offline
def test_deactivate_missing_by_names_unchanged():
    upsert_deadline("d1", "m", "s", "f", "old", "2026-12-01", [30], "a.pdf", 1)
    upsert_deadline("d2", "m", "s", "f", "other doc", "2026-12-01", [30], "z.pdf", 1)
    assert deactivate_missing_deadlines({"new"}, ["a.pdf"]) == 1 and _active_ids() == ["d2"]


# ----------------------------------------------------------------------------- two users, same filename
@pytest.mark.offline
def test_two_users_same_filename_sync_without_overwriting_each_other():
    rec_a, rec_b = _rec(ID_A, due="2027-01-31"), _rec(ID_B, due="2027-06-30")
    assert sync_deadlines_to_db(_payload(rec_a), [DOC], active_doc_ids=[ID_A]) == 1
    assert sync_deadlines_to_db(_payload(rec_b), [DOC], active_doc_ids=[ID_B]) == 1
    active = {d["source_document_id"]: d for d in get_active_deadlines()}
    assert set(active) == {ID_A, ID_B}                       # two rows, not one overwritten row
    assert active[ID_A]["due_date"] == "2027-01-31" and active[ID_B]["due_date"] == "2027-06-30"
    assert active[ID_A]["id"] != active[ID_B]["id"]

    # user A's record disappears: only A's deadline is deactivated, B keeps monitoring
    assert sync_deadlines_to_db(_payload(), [DOC], active_doc_ids=[ID_A]) == 0
    assert [d["source_document_id"] for d in get_active_deadlines()] == [ID_B]


@pytest.mark.offline
def test_removing_one_users_document_keeps_the_others_deadlines_active():
    sync_deadlines_to_db(_payload(_rec(ID_A)), [DOC], active_doc_ids=[ID_A])
    sync_deadlines_to_db(_payload(_rec(ID_B, due="2027-06-30")), [DOC], active_doc_ids=[ID_B])
    deactivate_deadlines_for_document(DOC, document_id=ID_A)
    assert [d["source_document_id"] for d in get_active_deadlines()] == [ID_B]


@pytest.mark.offline
def test_sync_with_empty_active_doc_ids_does_not_fall_back_to_names():
    upsert_deadline("legacy", "m", "s", "f", "legacy row", "2026-12-01", [30], DOC, 1)
    sync_deadlines_to_db(_payload(), [DOC], active_doc_ids=[])
    assert _active_ids() == ["legacy"]


@pytest.mark.offline
def test_alert_sent_for_one_document_does_not_suppress_same_name_other_document():
    sync_deadlines_to_db(_payload(_rec(ID_A)), [DOC], active_doc_ids=[ID_A])
    sync_deadlines_to_db(_payload(_rec(ID_B)), [DOC], active_doc_ids=[ID_B])
    by_doc = {d["source_document_id"]: d for d in get_active_deadlines()}
    a = by_doc[ID_A]
    log_alert_result("log-a", a["id"], a["due_date"], 30, "email", "rsga@example.it", "sent")
    assert is_alert_already_sent(a["id"], a["due_date"], 30, "email", "rsga@example.it") is True
    b = by_doc[ID_B]
    assert is_alert_already_sent(b["id"], b["due_date"], 30, "email", "rsga@example.it") is False
