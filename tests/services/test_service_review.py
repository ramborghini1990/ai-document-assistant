"""Review service: the grid round-trip is persisted per document, audited (in the same write) and idempotent."""
import dataclasses

import pandas as pd
import pytest

from app.domain.models import FieldStatus
from app.services.errors import ReviewRejected
from app.services.extraction import load_records, run_manual_extraction, run_pipeline_extraction
from app.services.ingestion import remove_document
from app.services.review import review_grid, save_review_grid
from svc_support import MODULE, ROUTE, SCHEMA


@pytest.fixture
def two(ctx, upload):
    a, b = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    ids = [a.document_id, b.document_id]
    run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    return a, b, ids


def _grid(ctx, ids):
    return review_grid(ctx, ids, MODULE, SCHEMA)


def _save(ctx, ids, df):
    return save_review_grid(ctx, ids, MODULE, SCHEMA, df)


def _events(ctx, doc):
    return ctx.repos.reviews.list_events(doc.document_id, tenant_id=ctx.tenant_id)


def _new_row(df, **cells):
    row = {c: "" for c in df.columns}
    row.update(cells)
    return pd.concat([df, pd.DataFrame([row])], ignore_index=True)


@pytest.mark.offline
def test_unchanged_grid_writes_no_events_and_no_result(ctx, two, monkeypatch):
    a, b, ids = two
    monkeypatch.setattr(ctx.repos.extractions, "replace_results", lambda *a_, **k: pytest.fail("result rewritten"))
    out = _save(ctx, ids, _grid(ctx, ids))
    assert (out.changed, out.saved_documents, out.events) == (False, 0, 0)
    assert _events(ctx, a) == [] and _events(ctx, b) == []


@pytest.mark.offline
def test_edited_cell_becomes_edited_with_one_audit_event_old_and_new(ctx, two):
    a, b, ids = two
    df = _grid(ctx, ids)
    df.loc[0, "corso_descrizione"] = "Antincendio"                       # row 0 is a.pdf (sorted by name)
    out = _save(ctx, ids, df)
    assert (out.changed, out.saved_documents, out.events) == (True, 1, 1)
    stored = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert stored["fields"]["corso_descrizione"]["status"] == "EDITED"
    assert stored["fields"]["corso_descrizione"]["normalized_value"] == "Antincendio"
    (event,) = _events(ctx, a)
    assert (event.field_name, event.reviewer_id, event.module_id, event.record_key, event.reason) \
        == ("corso_descrizione", ctx.user_id, MODULE, "p1-r1", None)
    assert event.old_value is not None and event.old_value.status is FieldStatus.EXTRACTED
    assert event.new_value.status is FieldStatus.EDITED and event.new_value.normalized_value == "Antincendio"
    assert _events(ctx, b) == []


@pytest.mark.offline
def test_saving_the_same_edit_again_is_idempotent_and_keeps_edited(ctx, two):
    a, b, ids = two
    df = _grid(ctx, ids)
    df.loc[0, "data_scadenza_rinnovo"] = "2030-01-01"
    _save(ctx, ids, df)
    again = _save(ctx, ids, df)                                           # a rerun re-submits the same grid
    assert (again.changed, again.events) == (False, 0) and len(_events(ctx, a)) == 1
    rec = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert rec["fields"]["data_scadenza_rinnovo"]["status"] == "EDITED"   # a derivation never overwrites EDITED


@pytest.mark.offline
def test_audit_and_result_are_written_together_or_not_at_all(ctx, two, monkeypatch):
    a, b, ids = two
    df = _grid(ctx, ids)
    df.loc[0, "corso_descrizione"] = "Antincendio"

    def boom(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr("app.storage.sqlite_extractions._write_result", boom)  # after the events were inserted
    with pytest.raises(RuntimeError):
        _save(ctx, ids, df)
    assert _events(ctx, a) == []                                          # rolled back with the result (ADR 0011)
    rec = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert rec["fields"]["corso_descrizione"]["status"] == "EXTRACTED"


@pytest.mark.offline
def test_blank_reviewer_is_refused_and_nothing_is_written(ctx, two):
    a, b, ids = two
    df = _grid(ctx, ids)
    df.loc[0, "corso_descrizione"] = "Antincendio"
    with pytest.raises(ReviewRejected, match="revisore"):
        _save(dataclasses.replace(ctx, reviewer_id="  "), ids, df)
    assert _events(ctx, a) == []
    rec = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert rec["fields"]["corso_descrizione"]["status"] == "EXTRACTED"


@pytest.mark.offline
def test_deleted_row_is_audited_as_missing_with_reason_row_deleted(ctx, two):
    a, b, ids = two
    df = _grid(ctx, ids)
    out = _save(ctx, ids, df.drop(index=0))                                # delete a.pdf's only row
    assert out.changed and out.saved_documents == 1
    events = _events(ctx, a)
    assert len(events) == len(df.columns) - 3                              # one per schema field
    assert {e.reason for e in events} == {"row_deleted"}
    assert all(e.new_value.status is FieldStatus.MISSING and e.new_value.normalized_value is None for e in events)
    assert [r["source_document"] for r in load_records(ctx, ids, MODULE, SCHEMA)] == ["b.pdf"]
    # the document stays "processed": the pipeline does not extract it again
    assert run_pipeline_extraction(ctx, ids, {a.document_id: ROUTE, b.document_id: ROUTE}, {}).n_tasks == 0


@pytest.mark.offline
def test_new_row_must_name_one_active_document_and_inherits_its_id(ctx, two):
    a, b, ids = two
    df = _new_row(_grid(ctx, ids), source_document="b.pdf", nominativo_dipendente="Luisa Neri")
    out = _save(ctx, ids, df)
    assert out.changed and out.saved_documents == 1
    added = [r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["fields"]["nominativo_dipendente"]["normalized_value"] == "Luisa Neri"]
    assert len(added) == 1 and added[0]["source_document_id"] == b.document_id
    assert added[0]["fields"]["nominativo_dipendente"]["status"] == "EDITED"
    assert {e.reason for e in _events(ctx, b)} == {"row_added"} and _events(ctx, a) == []


@pytest.mark.offline
@pytest.mark.parametrize("name", ["", "manual", "sconosciuto.pdf"])
def test_new_row_without_an_active_document_is_rejected_not_guessed(ctx, two, name):
    a, b, ids = two
    df = _new_row(_grid(ctx, ids), source_document=name, nominativo_dipendente="Luisa Neri")
    with pytest.raises(ReviewRejected, match="documento"):
        _save(ctx, ids, df)
    assert len(load_records(ctx, ids, MODULE, SCHEMA)) == 2 and _events(ctx, a) == [] and _events(ctx, b) == []


@pytest.mark.offline
def test_new_row_for_a_removed_or_foreign_document_is_rejected(ctx, other_tenant, two):
    a, b, ids = two
    df = _new_row(_grid(ctx, ids), source_document="b.pdf", nominativo_dipendente="Luisa Neri")
    with pytest.raises(ReviewRejected):
        _save(other_tenant, ids, df)                                       # the other tenant sees no such document
    remove_document(ctx, b.document_id)
    with pytest.raises(ReviewRejected):
        _save(ctx, ids, df)


@pytest.mark.offline
def test_reextracting_one_document_keeps_the_manual_edits_of_the_others(ctx, fakes, two):
    a, b, ids = two
    df = _grid(ctx, ids)
    df.loc[1, "corso_descrizione"] = "Antincendio"                         # row 1 is b.pdf
    _save(ctx, ids, df)
    fakes.extractor.due["a.pdf"] = "2028-05-05"
    run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)           # the old session code dropped b's edits
    by_doc = {r["source_document"]: r for r in load_records(ctx, ids, MODULE, SCHEMA)}
    assert by_doc["b.pdf"]["fields"]["corso_descrizione"]["status"] == "EDITED"
    assert by_doc["a.pdf"]["fields"]["data_scadenza_rinnovo"]["normalized_value"] == "2028-05-05"


@pytest.mark.offline
def test_audit_events_outlive_the_removed_document(ctx, two):
    a, b, ids = two
    df = _grid(ctx, ids)
    df.loc[0, "corso_descrizione"] = "Antincendio"
    _save(ctx, ids, df)
    remove_document(ctx, a.document_id)
    assert len(_events(ctx, a)) == 1


@pytest.mark.offline
def test_unknown_schema_is_rejected(ctx, two):
    a, b, ids = two
    with pytest.raises(ReviewRejected):
        save_review_grid(ctx, ids, MODULE, "no_such_schema", _grid(ctx, ids))
