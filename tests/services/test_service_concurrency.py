"""Another writer acting between a service's read and its write (ADR 0011). The interleaving is forced, so every case is
deterministic: `_just_before` runs the competing work right before the service's write reaches the repository. Real
threads against PostgreSQL are in `tests/storage_contract/test_live_concurrency.py`."""
import dataclasses
import itertools

import pytest

from app.domain.models import ExtractionResult
from app.services.deadlines import sync_deadlines
from app.services.errors import ExtractionFailed, NotFound, StaleGrid
from app.services.extraction import load_records, run_manual_extraction, run_pipeline_extraction
from app.services.ingestion import remove_document
from app.services.review import grid_version, review_grid, review_rows, save_review_grid, save_review_rows
from svc_support import MODULE, ROUTE, SCHEMA

OTHER = ("energy_utility", "energy_bill")
FIELD = "corso_descrizione"


@pytest.fixture
def two(ctx, upload):
    a, b = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    ids = [a.document_id, b.document_id]
    run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    return a, b, ids


def _just_before(monkeypatch, repo, method, competing, times=1):
    """Run `competing()` before the next `times` calls of `repo.method`. Calls made by `competing` itself pass through."""
    original = getattr(repo, method)
    left = [times]

    def wrapper(*args, **kwargs):
        if left[0]:
            left[0] -= 1
            remaining, left[0] = left[0], 0
            try:
                competing()
            finally:
                left[0] = remaining
        return original(*args, **kwargs)

    monkeypatch.setattr(repo, method, wrapper)


def _edit(ctx, ids, row, text, field=FIELD):
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[row, field] = text                                         # row 0 is a.pdf, row 1 is b.pdf
    return save_review_grid(ctx, ids, MODULE, SCHEMA, df)


def _record(ctx, ids, name):
    return next(r for r in load_records(ctx, ids, MODULE, SCHEMA) if r["source_document"] == name)


def _value(ctx, ids, name, field=FIELD):
    return _record(ctx, ids, name)["fields"][field]["normalized_value"]


def _events(ctx, doc, reason=...):
    found = ctx.repos.reviews.list_events(doc.document_id, tenant_id=ctx.tenant_id)
    return [e for e in found if reason is ... or e.reason == reason]


# ----------------------------------------------------------------------------- review
@pytest.mark.offline
@pytest.mark.parametrize("with_version", [True, False])               # the API path and the UI path
def test_a_review_landing_between_check_and_write_raises_stale_grid_and_writes_nothing(ctx, two, monkeypatch,
                                                                                       with_version):
    a, b, ids = two
    version = grid_version(ctx, ids, MODULE, SCHEMA)
    rows = review_rows(ctx, ids, MODULE, SCHEMA)
    rows[0][FIELD] = "Antincendio"
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: _edit(ctx, ids, 0, "Primo arrivato"))
    with pytest.raises(StaleGrid):
        save_review_rows(ctx, ids, MODULE, SCHEMA, rows, expected_version=version if with_version else None)
    assert _value(ctx, ids, "a.pdf") == "Primo arrivato"              # not silently reverted
    assert [e.new_value.normalized_value for e in _events(ctx, a)] == ["Primo arrivato"]


@pytest.mark.offline
def test_a_multi_document_review_conflict_saves_no_document_and_no_event(ctx, two, monkeypatch):
    a, b, ids = two
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[0, FIELD], df.loc[1, FIELD] = "Antincendio", "Antincendio"
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: _edit(ctx, ids, 1, "Altro"))
    with pytest.raises(StaleGrid):
        save_review_grid(ctx, ids, MODULE, SCHEMA, df)
    assert _value(ctx, ids, "a.pdf") == "Primo Soccorso" and _events(ctx, a) == []
    assert _value(ctx, ids, "b.pdf") == "Altro" and len(_events(ctx, b)) == 1


@pytest.mark.offline
def test_a_review_of_a_document_removed_meanwhile_is_not_found_and_writes_nothing(ctx, two, monkeypatch):
    a, b, ids = two
    df = review_grid(ctx, ids, MODULE, SCHEMA)
    df.loc[0, FIELD], df.loc[1, FIELD] = "Antincendio", "Antincendio"
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: remove_document(ctx, b.document_id))
    with pytest.raises(NotFound):
        save_review_grid(ctx, ids, MODULE, SCHEMA, df)
    assert _value(ctx, ids, "a.pdf") == "Primo Soccorso" and _events(ctx, a) == []


# ----------------------------------------------------------------------------- re-extraction
@pytest.mark.offline
def test_reextraction_audits_an_edit_saved_while_it_was_running(ctx, fakes, two, monkeypatch):
    a, b, ids = two
    fakes.extractor.calls.clear()
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: _edit(ctx, ids, 0, "Antincendio"))
    out = run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert dict(out.errors) == {} and out.total_records == 1
    (event,) = _events(ctx, a, "reextracted")
    assert event.old_value is not None and event.old_value.normalized_value == "Antincendio"
    assert _value(ctx, ids, "a.pdf") == "Primo Soccorso"
    assert len(fakes.extractor.calls) == 1                            # only the write is retried, never the model


@pytest.mark.offline
def test_a_persistent_conflict_fails_instead_of_overwriting(ctx, two, monkeypatch):
    a, b, ids = two
    counter = itertools.count()

    def keep_changing():
        stored = ctx.repos.extractions.load_result(a.document_id, SCHEMA, tenant_id=ctx.tenant_id)
        ctx.repos.extractions.save_result(
            a.document_id, ExtractionResult(schema=SCHEMA, module_id=MODULE, records=stored.records,
                                            errors={"giro": str(next(counter))}), tenant_id=ctx.tenant_id)

    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", keep_changing, times=100)
    out = run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert list(out.errors) == ["a.pdf"] and out.total_records == 0 and out.changed_routes == ()
    stored = ctx.repos.extractions.load_result(a.document_id, SCHEMA, tenant_id=ctx.tenant_id)
    assert "giro" in stored.errors                                    # the other writer's result is still there


@pytest.mark.offline
def test_a_document_removed_mid_batch_does_not_lose_the_other_results(ctx, fakes, two, monkeypatch):
    a, b, ids = two
    fakes.extractor.due["b.pdf"] = "2031-01-01"
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: remove_document(ctx, a.document_id))
    out = run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    assert list(out.errors) == ["a.pdf"] and out.total_records == 1
    assert _value(ctx, ids, "b.pdf", "data_scadenza_rinnovo") == "2031-01-01"


@pytest.mark.offline
def test_a_blank_reviewer_meeting_a_new_edit_mid_batch_keeps_the_other_results(ctx, fakes, two, monkeypatch):
    a, b, ids = two
    fakes.extractor.due["b.pdf"] = "2031-01-01"
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: _edit(ctx, ids, 0, "Antincendio"))
    out = run_manual_extraction(dataclasses.replace(ctx, reviewer_id=""), ids, MODULE, SCHEMA)
    assert list(out.errors) == ["a.pdf"] and "revisore" in out.errors["a.pdf"]
    assert _value(ctx, ids, "a.pdf") == "Antincendio"                 # never discarded without an audit identity
    assert _value(ctx, ids, "b.pdf", "data_scadenza_rinnovo") == "2031-01-01"


@pytest.mark.offline
def test_eviction_audits_an_edit_saved_while_the_route_was_changing(ctx, two, monkeypatch):
    a, b, ids = two
    previous = {a.document_id: ROUTE, b.document_id: ROUTE}
    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", lambda: _edit(ctx, ids, 0, "Antincendio"))
    run_pipeline_extraction(ctx, ids, {a.document_id: OTHER, b.document_id: ROUTE}, previous)
    (event,) = _events(ctx, a, "route_changed")
    assert event.old_value is not None and event.old_value.normalized_value == "Antincendio"


@pytest.mark.offline
def test_an_eviction_that_keeps_conflicting_stops_before_any_model_call(ctx, fakes, two, monkeypatch):
    a, b, ids = two
    fakes.extractor.calls.clear()
    counter = itertools.count()

    def keep_changing():
        stored = ctx.repos.extractions.load_result(a.document_id, SCHEMA, tenant_id=ctx.tenant_id)
        ctx.repos.extractions.save_result(
            a.document_id, ExtractionResult(schema=SCHEMA, module_id=MODULE, records=stored.records,
                                            errors={"giro": str(next(counter))}), tenant_id=ctx.tenant_id)

    _just_before(monkeypatch, ctx.repos.extractions, "replace_results", keep_changing, times=100)
    with pytest.raises(ExtractionFailed):
        run_pipeline_extraction(ctx, ids, {a.document_id: OTHER, b.document_id: ROUTE},
                                {a.document_id: ROUTE, b.document_id: ROUTE})
    assert fakes.extractor.calls == [] and _value(ctx, ids, "a.pdf") == "Primo Soccorso"


# ----------------------------------------------------------------------------- deadlines
DUE = "data_scadenza_rinnovo"


def _active(ctx):
    return {d.source_document_id: d.due_date for d in ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id)}


@pytest.mark.offline
def test_sync_never_reactivates_deadlines_of_a_removed_document(ctx, two, monkeypatch):
    a, b, ids = two
    sync_deadlines(ctx, ids)
    _just_before(monkeypatch, ctx.repos.deadlines, "sync_documents", lambda: remove_document(ctx, a.document_id))
    assert sync_deadlines(ctx, ids) == 1
    assert list(_active(ctx)) == [b.document_id]


@pytest.mark.offline
def test_sync_rebuilds_when_records_change_under_it(ctx, two, monkeypatch):
    a, b, ids = two
    _just_before(monkeypatch, ctx.repos.deadlines, "sync_documents",
                 lambda: _edit(ctx, ids, 0, "2031-05-05", DUE))
    sync_deadlines(ctx, ids)
    assert _active(ctx)[a.document_id] == "2031-05-05"             # not the date read before the edit


@pytest.mark.offline
def test_a_sync_that_keeps_conflicting_leaves_the_registry_unchanged(ctx, two, monkeypatch):
    a, b, ids = two
    sync_deadlines(ctx, ids)
    before = _active(ctx)
    days = itertools.count(1)
    _just_before(monkeypatch, ctx.repos.deadlines, "sync_documents",
                 lambda: _edit(ctx, ids, 0, f"2031-05-{next(days):02d}", DUE), times=100)
    with pytest.raises(StaleGrid):
        sync_deadlines(ctx, ids)
    assert _active(ctx) == before
