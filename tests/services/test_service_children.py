"""Child records through the services (ADR 0016): review grid, audit trail, re-extraction audit and deadline sync.

Uses the real iso_14001::regulatory_authorization schema and a fake extractor that builds children through the real
normalization. Real SQLite repositories on the `isolated_database` fixture.
"""
import dataclasses

import pandas as pd
import pytest

from app.domain.models import FieldStatus
from app.services.deadlines import sync_deadlines
from app.services.errors import ReviewRejected, StaleGrid
from app.services.extraction import load_records, run_manual_extraction
from app.services.ingestion import remove_document
from app.services.review import (
    CHILD_ADDED,
    CHILD_DELETED,
    ROW_DELETED,
    grid_version,
    review_child_grid,
    review_child_rows,
    review_grid,
    save_review_grid,
    save_review_rows,
)
from app.storage.errors import ResultConflict
from child_support import PERMIT_ROUTE, PERMIT_SET, PermitExtractor, raw_condition

MODULE, SCHEMA = PERMIT_ROUTE


@pytest.fixture
def pctx(ctx):
    return dataclasses.replace(ctx, extract_fn=PermitExtractor())


@pytest.fixture
def permit(pctx, upload):
    doc = upload("a.pdf", "alfa", pctx)
    run_manual_extraction(pctx, [doc.document_id], MODULE, SCHEMA)
    return doc, [doc.document_id]


def _kids(ctx, ids):
    return load_records(ctx, ids, MODULE, SCHEMA)[0]["children"][PERMIT_SET]


def _events(ctx, doc, **kw):
    return ctx.repos.reviews.list_events(doc.document_id, tenant_id=ctx.tenant_id, **kw)


def _grids(ctx, ids):
    return review_grid(ctx, ids, MODULE, SCHEMA), review_child_grid(ctx, ids, MODULE, SCHEMA, PERMIT_SET)


def _save(ctx, ids, parent_df, child_df):
    return save_review_grid(ctx, ids, MODULE, SCHEMA, parent_df, edited_children={PERMIT_SET: child_df})


def _row(df, **cells):
    row = {c: "" for c in df.columns}
    row.update(cells)
    return pd.concat([df, pd.DataFrame([row])], ignore_index=True)


# ----------------------------------------------------------------------------- the grid
@pytest.mark.offline
def test_child_grid_lists_the_children_of_the_stored_records(pctx, permit):
    doc, ids = permit
    grid = review_child_grid(pctx, ids, MODULE, SCHEMA, PERMIT_SET)
    assert grid[["_rid", "_cid", "testo", "scadenza", "scadenza_testo", "responsabile"]].values.tolist() == [
        ["0", "c1", "Installare il misuratore", "2026-12-31", "entro il 31/12/2026", "Ing. Rossi"],
        ["0", "c2", "Inviare il piano", "", "entro 90 giorni dal rilascio", "Resp. ambiente"]]
    rows = review_child_rows(pctx, ids, MODULE, SCHEMA, PERMIT_SET)
    assert [r["_cid"] for r in rows] == ["c1", "c2"] and rows[1]["scadenza"] == ""


@pytest.mark.offline
def test_child_grid_rejects_an_unknown_set_or_schema(pctx, permit):
    _, ids = permit
    with pytest.raises(ReviewRejected):
        review_child_grid(pctx, ids, MODULE, SCHEMA, "nope")
    with pytest.raises(ReviewRejected):
        review_child_grid(pctx, ids, MODULE, "nope", PERMIT_SET)


# ----------------------------------------------------------------------------- saving and audit
@pytest.mark.offline
def test_unchanged_grids_write_nothing(pctx, permit, monkeypatch):
    doc, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    monkeypatch.setattr(pctx.repos.extractions, "replace_results", lambda *a, **k: pytest.fail("result rewritten"))
    out = _save(pctx, ids, parent_df, child_df)
    assert (out.changed, out.saved_documents, out.events) == (False, 0, 0)
    assert _events(pctx, doc) == []


@pytest.mark.offline
def test_child_cell_edit_is_persisted_and_audited_with_its_child_path(pctx, permit):
    doc, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[0, "testo"] = "Installare il misuratore fiscale"
    out = _save(pctx, ids, parent_df, child_df)
    assert (out.changed, out.saved_documents, out.events) == (True, 1, 1)
    (event,) = _events(pctx, doc)
    assert event.field_name == f"{PERMIT_SET}[c1].testo" and event.record_key == "p1-r1"
    assert event.schema_name == SCHEMA and event.module_id == MODULE and event.reason is None
    assert event.source_page == 2 and event.reviewer_id == pctx.user_id
    assert event.old_value.status is FieldStatus.EXTRACTED and event.new_value.status is FieldStatus.EDITED
    assert event.new_value.normalized_value == "Installare il misuratore fiscale"
    kid = _kids(pctx, ids)[0]
    assert kid["child_key"] == "c1" and kid["fields"]["testo"]["status"] == "EDITED"
    assert _kids(pctx, ids)[1]["fields"]["testo"]["status"] == "EXTRACTED"          # the sibling is untouched


@pytest.mark.offline
def test_saving_only_the_record_grid_keeps_the_children(pctx, permit):
    doc, ids = permit
    before = _kids(pctx, ids)
    parent_df = review_grid(pctx, ids, MODULE, SCHEMA)
    parent_df.loc[0, "ente_rilascio"] = "Regione Piemonte"
    save_review_grid(pctx, ids, MODULE, SCHEMA, parent_df)
    assert _kids(pctx, ids) == before
    assert [e.field_name for e in _events(pctx, doc)] == ["ente_rilascio"]


@pytest.mark.offline
def test_child_row_added_and_deleted_are_audited_field_by_field(pctx, permit):
    doc, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    child_df = _row(child_df.drop(index=1), _rid="0", testo="Nuova condizione", scadenza="2028-01-31",
                    responsabile="Dott. Bianchi")
    out = _save(pctx, ids, parent_df, child_df)
    kids = _kids(pctx, ids)
    assert [k["child_key"] for k in kids][0] == "c1" and len(kids) == 2 and kids[1]["child_key"].startswith("m")
    added_key = kids[1]["child_key"]
    events = _events(pctx, doc)
    assert out.events == len(events)
    added = [e for e in events if e.reason == CHILD_ADDED]
    deleted = [e for e in events if e.reason == CHILD_DELETED]
    assert {e.field_name for e in added} == {f"{PERMIT_SET}[{added_key}].{n}"
                                             for n in ("testo", "scadenza_testo", "scadenza", "responsabile")}
    assert {e.field_name for e in deleted} == {f"{PERMIT_SET}[c2].{n}"
                                               for n in ("testo", "scadenza_testo", "scadenza", "responsabile")}
    testo_added = next(e for e in added if e.field_name.endswith(".testo"))
    assert testo_added.old_value is None and testo_added.new_value.normalized_value == "Nuova condizione"
    testo_deleted = next(e for e in deleted if e.field_name.endswith(".testo"))
    assert testo_deleted.new_value.status is FieldStatus.MISSING and testo_deleted.old_value.normalized_value == "Inviare il piano"


@pytest.mark.offline
def test_deleting_a_record_audits_its_children_as_row_deleted(pctx, permit):
    doc, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    save_review_grid(pctx, ids, MODULE, SCHEMA, parent_df.iloc[0:0], edited_children={PERMIT_SET: child_df.iloc[0:0]})
    reasons = {e.field_name: e.reason for e in _events(pctx, doc)}
    assert reasons[f"{PERMIT_SET}[c1].testo"] == ROW_DELETED and reasons["numero_atto_protocollo"] == ROW_DELETED
    assert load_records(pctx, ids, MODULE, SCHEMA) == []


@pytest.mark.offline
def test_inconsistent_child_rows_are_rejected_and_nothing_is_written(pctx, permit):
    doc, ids = permit
    for bad in ({"_cid": "zz"}, {"_rid": "7"}, {"_rid": ""}):
        parent_df, child_df = _grids(pctx, ids)
        child_df.loc[0, list(bad)] = list(bad.values())
        with pytest.raises(ReviewRejected, match="Riga 1 di 'prescrizioni_con_scadenza'"):    # Italian, row named
            _save(pctx, ids, parent_df, child_df)
    parent_df, child_df = _grids(pctx, ids)
    with pytest.raises(ReviewRejected, match="sconosciuto"):
        save_review_grid(pctx, ids, MODULE, SCHEMA, parent_df, edited_children={"altro": child_df})
    assert _events(pctx, doc) == []


@pytest.mark.offline
def test_a_blank_reviewer_cannot_save_a_child_edit(pctx, permit):
    _, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[0, "testo"] = "Cambiato"
    anonymous = dataclasses.replace(pctx, user_id="", reviewer_id="")
    with pytest.raises(ReviewRejected):
        _save(anonymous, ids, parent_df, child_df)


@pytest.mark.offline
def test_a_child_edit_made_while_saving_raises_stale_grid(pctx, permit, monkeypatch):
    _, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[0, "testo"] = "Cambiato"

    def conflict(*_a, **_k):
        raise ResultConflict("changed")

    monkeypatch.setattr(pctx.repos.extractions, "replace_results", conflict)
    with pytest.raises(StaleGrid):
        _save(pctx, ids, parent_df, child_df)


@pytest.mark.offline
def test_grid_version_changes_when_a_child_changes(pctx, permit):
    _, ids = permit
    before = grid_version(pctx, ids, MODULE, SCHEMA)
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[0, "responsabile"] = "Ing. Verdi"
    _save(pctx, ids, parent_df, child_df)
    assert grid_version(pctx, ids, MODULE, SCHEMA) != before


# ----------------------------------------------------------------------------- JSON rows (API)
@pytest.mark.offline
def test_save_review_rows_with_children(pctx, permit):
    doc, ids = permit
    rows = [{k: v for k, v in r.items()} for r in review_rows_for(pctx, ids)]
    child_rows = review_child_rows(pctx, ids, MODULE, SCHEMA, PERMIT_SET)
    child_rows[0]["scadenza"] = "2027-03-31"
    child_rows.append({"_rid": "0", "testo": "Aggiunta via API"})                 # a new row sets only what it needs
    out = save_review_rows(pctx, ids, MODULE, SCHEMA, rows, edited_children={PERMIT_SET: child_rows})
    assert out.changed
    kids = _kids(pctx, ids)
    assert kids[0]["fields"]["scadenza"]["normalized_value"] == "2027-03-31" and kids[0]["fields"]["scadenza"]["status"] == "EDITED"
    assert kids[2]["fields"]["testo"]["normalized_value"] == "Aggiunta via API"


def review_rows_for(ctx, ids):
    from app.services.review import review_rows
    return review_rows(ctx, ids, MODULE, SCHEMA)


@pytest.mark.offline
def test_save_review_rows_rejects_unknown_and_missing_child_columns(pctx, permit):
    _, ids = permit
    rows = review_rows_for(pctx, ids)
    child_rows = review_child_rows(pctx, ids, MODULE, SCHEMA, PERMIT_SET)
    with pytest.raises(ReviewRejected, match="colonne sconosciute"):
        save_review_rows(pctx, ids, MODULE, SCHEMA, rows, edited_children={PERMIT_SET: [{**child_rows[0], "x": "1"}]})
    partial = {k: v for k, v in child_rows[0].items() if k != "testo"}
    with pytest.raises(ReviewRejected, match="colonne mancanti"):
        save_review_rows(pctx, ids, MODULE, SCHEMA, rows, edited_children={PERMIT_SET: [partial]})
    with pytest.raises(ReviewRejected, match="sconosciuto"):
        save_review_rows(pctx, ids, MODULE, SCHEMA, rows, edited_children={"altro": []})


@pytest.mark.offline
def test_save_review_rows_without_children_keeps_them(pctx, permit):
    _, ids = permit
    before = _kids(pctx, ids)
    rows = review_rows_for(pctx, ids)
    rows[0]["ente_rilascio"] = "Regione"
    save_review_rows(pctx, ids, MODULE, SCHEMA, rows)
    assert _kids(pctx, ids) == before


# ----------------------------------------------------------------------------- re-extraction
@pytest.mark.offline
def test_reextracting_audits_the_edited_child_values_it_overwrites(pctx, permit):
    doc, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[0, "testo"] = "Testo del revisore"
    _save(pctx, ids, parent_df, child_df)
    run_manual_extraction(pctx, ids, MODULE, SCHEMA)
    (event,) = [e for e in _events(pctx, doc) if e.reason == "reextracted"]
    assert event.field_name == f"{PERMIT_SET}[c1].testo" and event.record_key == "p1-r1"
    assert event.old_value.status is FieldStatus.EDITED and event.old_value.normalized_value == "Testo del revisore"
    assert event.new_value.normalized_value == "Installare il misuratore"
    assert _kids(pctx, ids)[0]["fields"]["testo"]["status"] == "EXTRACTED"


@pytest.mark.offline
def test_reextracting_to_fewer_children_audits_the_edited_one_that_vanished(pctx, permit):
    doc, ids = permit
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[1, "responsabile"] = "Ing. Verdi"                                  # edit the second child
    _save(pctx, ids, parent_df, child_df)
    pctx.extract_fn.conditions = pctx.extract_fn.conditions[:1]
    run_manual_extraction(pctx, ids, MODULE, SCHEMA)
    (event,) = [e for e in _events(pctx, doc) if e.reason == "reextracted"]
    assert event.field_name == f"{PERMIT_SET}[c2].responsabile" and event.new_value.status is FieldStatus.MISSING


# ----------------------------------------------------------------------------- deadlines
def _deadlines(ctx):
    return sorted(ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id), key=lambda d: d.due_date)


@pytest.mark.offline
def test_sync_creates_one_deadline_per_child_with_a_date_and_none_for_relative_terms(pctx, permit):
    doc, ids = permit
    assert sync_deadlines(pctx, ids) == 1                       # c1 has an explicit date, c2 only "entro 90 giorni"
    (d,) = _deadlines(pctx)
    assert d.field_name == f"{PERMIT_SET}.scadenza" and d.due_date == "2026-12-31"
    assert d.description == "Installare il misuratore — Ing. Rossi" and d.source_document_id == doc.document_id
    assert d.source_page == 2 and tuple(d.thresholds) == (60, 30, 15)


@pytest.mark.offline
def test_a_child_deadline_keeps_its_id_through_a_review_edit_and_follows_the_new_date(pctx, permit):
    doc, ids = permit
    sync_deadlines(pctx, ids)
    (before,) = _deadlines(pctx)
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[0, "scadenza"] = "2027-02-28"
    child_df.loc[0, "testo"] = "Testo corretto"
    _save(pctx, ids, parent_df, child_df)
    sync_deadlines(pctx, ids)
    (after,) = _deadlines(pctx)
    assert after.deadline_id == before.deadline_id and after.due_date == "2027-02-28"
    assert after.description.startswith("Testo corretto")


@pytest.mark.offline
def test_a_date_added_to_a_relative_child_creates_its_deadline_and_a_deleted_child_loses_it(pctx, permit):
    doc, ids = permit
    sync_deadlines(pctx, ids)
    parent_df, child_df = _grids(pctx, ids)
    child_df.loc[1, "scadenza"] = "2027-05-15"
    _save(pctx, ids, parent_df, child_df)
    assert sync_deadlines(pctx, ids) == 2
    parent_df, child_df = _grids(pctx, ids)
    _save(pctx, ids, parent_df, child_df.drop(index=0).reset_index(drop=True))
    assert sync_deadlines(pctx, ids) == 1
    assert [d.due_date for d in _deadlines(pctx)] == ["2027-05-15"]


@pytest.mark.offline
def test_removing_the_document_deactivates_its_child_deadlines(pctx, permit):
    doc, ids = permit
    sync_deadlines(pctx, ids)
    assert len(_deadlines(pctx)) == 1
    remove_document(pctx, doc.document_id)
    sync_deadlines(pctx, ids)
    assert _deadlines(pctx) == []


# ----------------------------------------------------------------------------- records stored before child sets existed
@pytest.fixture
def legacy(pctx, permit):
    """The same permit as stored by the old schema: conditions in one flat text field, no `children` key."""
    from app.domain.models import ExtractionResult, Record
    doc, ids = permit
    rec = load_records(pctx, ids, MODULE, SCHEMA)[0]
    rec.pop("children")
    flat = "Trasmissione collaudo || entro 60 giorni\nRinnovo fideiussione || 31/12/2026"
    rec["fields"][PERMIT_SET] = {"raw_value": flat, "normalized_value": flat, "status": "EXTRACTED"}
    pctx.repos.extractions.save_result(doc.document_id, ExtractionResult(
        schema=SCHEMA, module_id=MODULE, records=(Record.from_dict(rec),), processed_documents=("a.pdf",)))
    return doc, ids, flat


@pytest.mark.offline
def test_opening_the_review_of_a_legacy_record_writes_nothing_and_keeps_its_conditions(pctx, legacy, monkeypatch):
    doc, ids, flat = legacy
    parent_df, child_df = _grids(pctx, ids)
    assert child_df.empty                                         # nothing is invented from the flat text
    monkeypatch.setattr(pctx.repos.extractions, "replace_results", lambda *a, **k: pytest.fail("result rewritten"))
    out = _save(pctx, ids, parent_df, child_df)                   # what the page submits on every rerun
    assert (out.changed, out.saved_documents, out.events) == (False, 0, 0)
    stored = load_records(pctx, ids, MODULE, SCHEMA)[0]
    assert stored["fields"][PERMIT_SET]["raw_value"] == flat and "children" not in stored
    assert _events(pctx, doc) == []


@pytest.mark.offline
def test_editing_another_field_of_a_legacy_record_keeps_its_conditions_and_audits_only_the_edit(pctx, legacy):
    doc, ids, flat = legacy
    parent_df, child_df = _grids(pctx, ids)
    parent_df.loc[0, "ente_rilascio"] = "Regione Piemonte"
    out = _save(pctx, ids, parent_df, child_df)
    assert (out.changed, out.events) == (True, 1)
    stored = load_records(pctx, ids, MODULE, SCHEMA)[0]
    assert stored["fields"][PERMIT_SET]["raw_value"] == flat and "children" not in stored
    assert [e.field_name for e in _events(pctx, doc)] == ["ente_rilascio"]


@pytest.mark.offline
def test_adding_a_child_to_a_legacy_record_then_saving_again_keeps_the_flat_text_and_writes_nothing(pctx, legacy,
                                                                                                     monkeypatch):
    doc, ids, flat = legacy
    parent_df, child_df = _grids(pctx, ids)
    child_df = _row(child_df, _rid="0", testo="Nuova prescrizione", scadenza="2026-12-31")
    assert _save(pctx, ids, parent_df, child_df).changed
    stored = load_records(pctx, ids, MODULE, SCHEMA)[0]
    assert stored["fields"][PERMIT_SET]["raw_value"] == flat and len(stored["children"][PERMIT_SET]) == 1
    events = _events(pctx, doc)
    parent_df, child_df = _grids(pctx, ids)                       # the next rerun, grids untouched
    monkeypatch.setattr(pctx.repos.extractions, "replace_results", lambda *a, **k: pytest.fail("result rewritten"))
    out = _save(pctx, ids, parent_df, child_df)
    assert (out.changed, out.saved_documents, out.events) == (False, 0, 0)
    assert load_records(pctx, ids, MODULE, SCHEMA)[0]["fields"][PERMIT_SET]["raw_value"] == flat
    assert _events(pctx, doc) == events


@pytest.mark.offline
def test_deleting_a_legacy_record_audits_its_flat_text(pctx, legacy):
    doc, ids, flat = legacy
    parent_df, child_df = _grids(pctx, ids)
    out = _save(pctx, ids, parent_df.iloc[0:0], child_df)
    assert out.changed
    gone = [e for e in _events(pctx, doc) if e.field_name == PERMIT_SET]
    assert len(gone) == 1 and gone[0].reason == ROW_DELETED
    assert gone[0].old_value is not None and gone[0].old_value.raw_value == flat
