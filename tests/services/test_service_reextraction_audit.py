"""Re-extracting a document replaces its stored result; every EDITED value that is thrown away is audited first
(ISO 14001 trail: an edit is never lost without a record)."""
import dataclasses

import pytest

from app.domain.models import FieldStatus
from app.services.errors import ReviewRejected
from app.services.extraction import load_records, run_manual_extraction, run_pipeline_extraction
from app.services.review import review_grid, save_review_grid
from svc_support import MODULE, ROUTE, SCHEMA

OTHER = ("energy_utility", "energy_bill")


@pytest.fixture
def edited(ctx, upload):
    """Two extracted documents; a.pdf's course description was edited by a reviewer."""
    a, b = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    ids = [a.document_id, b.document_id]
    run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[0, "corso_descrizione"] = "Antincendio"
    df.loc[1, "corso_descrizione"] = "Primo Soccorso avanzato"                # b.pdf is edited too
    save_review_grid(ctx, ids, MODULE, SCHEMA, df)
    return a, b, ids


def _by_reason(ctx, doc, reason):
    return [e for e in ctx.repos.reviews.list_events(doc.document_id) if e.reason == reason]


@pytest.mark.offline
def test_reextracting_a_document_audits_the_edited_values_it_overwrites(ctx, edited):
    a, b, ids = edited
    run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    (event,) = _by_reason(ctx, a, "reextracted")
    assert (event.field_name, event.record_key, event.module_id, event.reviewer_id) \
        == ("corso_descrizione", "p1-r1", MODULE, ctx.user_id)
    assert event.old_value is not None and event.old_value.status is FieldStatus.EDITED
    assert event.old_value.normalized_value == "Antincendio"
    assert event.new_value.status is FieldStatus.EXTRACTED and event.new_value.normalized_value == "Primo Soccorso"
    rec = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert rec["fields"]["corso_descrizione"]["status"] == "EXTRACTED"
    assert _by_reason(ctx, b, "reextracted") == []                            # b.pdf was not re-extracted


@pytest.mark.offline
def test_reextracting_without_edits_writes_no_audit_event(ctx, upload):
    a = upload("a.pdf", "alfa")
    run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert ctx.repos.reviews.list_events(a.document_id) == []


@pytest.mark.offline
def test_a_failed_reextraction_audits_the_discarded_edits_as_missing(ctx, fakes, edited):
    a, b, ids = edited
    fakes.extractor.fail_for["a.pdf"] = "quota esaurita"
    out = run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert "a.pdf" in out.errors
    (event,) = _by_reason(ctx, a, "reextracted")
    assert event.old_value is not None and event.old_value.status is FieldStatus.EDITED
    assert event.new_value.status is FieldStatus.MISSING and event.new_value.normalized_value is None


@pytest.mark.offline
def test_a_blank_reviewer_refuses_to_discard_edits_and_leaves_the_stored_result(ctx, edited):
    a, b, ids = edited
    with pytest.raises(ReviewRejected, match="revisore"):
        run_manual_extraction(dataclasses.replace(ctx, reviewer_id=" "), [a.document_id], MODULE, SCHEMA)
    rec = next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == "a.pdf")
    assert rec["fields"]["corso_descrizione"]["status"] == "EDITED"
    assert _by_reason(ctx, a, "reextracted") == []


@pytest.mark.offline
def test_a_blank_reviewer_refuses_the_whole_batch_before_any_model_call_or_replacement(ctx, fakes, edited):
    a, b, ids = edited                                                       # both documents carry edits
    fakes.extractor.calls.clear()
    blank = dataclasses.replace(ctx, reviewer_id="")
    with pytest.raises(ReviewRejected, match="revisore"):
        run_manual_extraction(blank, ids, MODULE, SCHEMA)
    with pytest.raises(ReviewRejected, match="revisore"):
        run_pipeline_extraction(blank, ids, {a.document_id: OTHER, b.document_id: ROUTE},
                                {a.document_id: ROUTE, b.document_id: ROUTE})
    assert fakes.extractor.calls == []                                       # no model call was made
    statuses = {r["source_document"]: r["fields"]["corso_descrizione"]["status"]
                for r in load_records(ctx, ids, MODULE, SCHEMA)}
    assert statuses == {"a.pdf": "EDITED", "b.pdf": "EDITED"}                # nothing replaced, nothing audited
    assert _by_reason(ctx, a, "reextracted") == [] and _by_reason(ctx, b, "route_changed") == []


@pytest.mark.offline
def test_moving_a_document_to_another_route_audits_the_edits_it_evicts(ctx, edited):
    a, b, ids = edited
    previous = {a.document_id: ROUTE, b.document_id: ROUTE}                 # what an earlier pipeline run recorded
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[0, "nominativo_dipendente"] = "Luisa Neri"
    save_review_grid(ctx, ids, MODULE, SCHEMA, df)
    run_pipeline_extraction(ctx, ids, {a.document_id: OTHER, b.document_id: ROUTE}, previous)
    evicted = _by_reason(ctx, a, "route_changed")
    assert {e.field_name for e in evicted} == {"corso_descrizione", "nominativo_dipendente"}
    assert all(e.old_value is not None and e.old_value.status is FieldStatus.EDITED for e in evicted)
    assert all(e.new_value.status is FieldStatus.MISSING for e in evicted)
