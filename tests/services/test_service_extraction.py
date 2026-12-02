"""Extraction service: manual extraction and the platform pipeline persist per (document, schema) in the repositories."""
import threading

import pytest

from app.services.errors import ExtractionFailed, NoDocuments
from app.services.extraction import load_payload, load_records, run_manual_extraction, run_pipeline_extraction
from svc_support import MODULE, ROUTE, SCHEMA

OTHER = ("energy_utility", "energy_bill")


def _two(upload):
    return upload("a.pdf", "alfa"), upload("b.pdf", "beta")


@pytest.mark.offline
def test_manual_extraction_persists_each_document_under_its_own_id(ctx, fakes, upload):
    a, b = _two(upload)
    out = run_manual_extraction(ctx, [a.document_id, b.document_id], MODULE, SCHEMA)
    assert (out.n_tasks, out.total_records, dict(out.errors), out.changed_routes) == (2, 2, {}, (ROUTE,))
    for doc in (a, b):
        stored = ctx.repos.extractions.load_result(doc.document_id, SCHEMA)
        assert stored is not None and stored.module_id == MODULE
        assert [r.source_document_id for r in stored.records] == [doc.document_id]
        assert stored.processed_documents == (doc.name,)
    payload = load_payload(ctx, [a.document_id, b.document_id])[MODULE][SCHEMA]
    assert [r["source_document"] for r in payload["records"]] == ["a.pdf", "b.pdf"]
    assert payload["total_records"] == 2 and payload["processed_documents"] == ["a.pdf", "b.pdf"]


@pytest.mark.offline
def test_second_run_replaces_only_the_chosen_documents(ctx, fakes, upload):
    a, b = _two(upload)
    ids = [a.document_id, b.document_id]
    run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    fakes.extractor.calls.clear()
    fakes.extractor.due["a.pdf"] = "2028-05-05"
    run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert fakes.extractor.calls == ["a.pdf"]
    by_doc = {r["source_document"]: r["fields"]["data_scadenza_rinnovo"]["normalized_value"]
              for r in load_records(ctx, ids, MODULE, SCHEMA)}
    assert by_doc == {"a.pdf": "2028-05-05", "b.pdf": "2027-01-31"}


@pytest.mark.offline
def test_a_failing_document_is_recorded_and_the_others_are_saved(ctx, fakes, upload):
    a, b = _two(upload)
    fakes.extractor.fail_for["b.pdf"] = "quota esaurita"
    out = run_manual_extraction(ctx, [a.document_id, b.document_id], MODULE, SCHEMA)
    assert dict(out.errors) == {"b.pdf": "quota esaurita"} and out.total_records == 1
    payload = load_payload(ctx, [a.document_id, b.document_id])[MODULE][SCHEMA]
    assert [r["source_document"] for r in payload["records"]] == ["a.pdf"]
    assert payload["errors"] == {"b.pdf": "quota esaurita"} and payload["processed_documents"] == ["a.pdf"]


@pytest.mark.offline
def test_a_record_without_the_upload_id_is_refused_never_stamped(ctx, fakes, upload):
    a = upload("a.pdf", "alfa")
    fakes.extractor.drop_id = True
    out = run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert "source_document_id" in out.errors["a.pdf"] and out.total_records == 0
    assert load_records(ctx, [a.document_id], MODULE, SCHEMA) == []


@pytest.mark.offline
def test_a_record_with_an_unknown_key_is_refused_naming_the_key(ctx, fakes, upload):
    a = upload("a.pdf", "alfa")
    fakes.extractor.extra_key = True
    out = run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    assert "surprise" in out.errors["a.pdf"]
    assert load_records(ctx, [a.document_id], MODULE, SCHEMA) == []


@pytest.mark.offline
@pytest.mark.parametrize("module,schema", [(MODULE, "no_such_schema"), ("no_module", SCHEMA)])
def test_unknown_module_or_schema_is_rejected_before_any_model_call(ctx, fakes, upload, module, schema):
    a = upload("a.pdf", "alfa")
    with pytest.raises(ExtractionFailed):
        run_manual_extraction(ctx, [a.document_id], module, schema)
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_empty_or_foreign_workspace_raises_no_documents_without_a_model_call(ctx, other_tenant, fakes, upload):
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    with pytest.raises(NoDocuments):
        run_manual_extraction(ctx, [], MODULE, SCHEMA)
    with pytest.raises(NoDocuments):
        run_manual_extraction(ctx, [theirs.document_id], MODULE, SCHEMA)
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_every_field_status_survives_persist_and_reload_unchanged(ctx, upload):
    a = upload("a.pdf", "alfa")
    statuses = ["EXTRACTED", "EDITED", "CALCULATED", "UNCERTAIN", "MISSING"]

    def extract(pages, schema_name, *, module_id=None, source_document="", source_document_id=None):
        fields = {f"campo_{s.lower()}": {"raw_value": None if s == "MISSING" else "x",
                                          "normalized_value": None if s in ("MISSING", "UNCERTAIN") else "x",
                                          "status": s} for s in statuses}
        return {"records": [{"source_document": source_document, "source_document_id": source_document_id,
                             "source_page": 1, "record_key": "p1-r1", "fields": fields,
                             "warnings": ["ungrounded:campo_uncertain"]}]}

    import dataclasses
    run_manual_extraction(dataclasses.replace(ctx, extract_fn=extract), [a.document_id], MODULE, SCHEMA)
    (record,) = load_records(ctx, [a.document_id], MODULE, SCHEMA)
    assert [f["status"] for f in record["fields"].values()] == statuses
    assert record["warnings"] == ["ungrounded:campo_uncertain"] and record["record_key"] == "p1-r1"


@pytest.mark.offline
def test_pipeline_extracts_only_pending_documents(ctx, fakes, upload):
    a, b = _two(upload)
    routes = {a.document_id: ROUTE, b.document_id: ROUTE}
    ids = list(routes)
    first = run_pipeline_extraction(ctx, ids, routes, {})
    assert first.n_tasks == 2 and dict(first.routed_to) == routes
    fakes.extractor.calls.clear()
    second = run_pipeline_extraction(ctx, ids, routes, first.routed_to)
    assert second.n_tasks == 0 and fakes.extractor.calls == []


@pytest.mark.offline
def test_changing_the_route_evicts_only_the_old_route_of_that_document(ctx, fakes, upload):
    a, b = _two(upload)
    ids = [a.document_id, b.document_id]
    first = run_pipeline_extraction(ctx, ids, {a.document_id: ROUTE, b.document_id: ROUTE}, {})
    moved = run_pipeline_extraction(ctx, ids, {a.document_id: OTHER, b.document_id: ROUTE}, first.routed_to)
    payload = load_payload(ctx, ids)
    assert [r["source_document"] for r in payload[MODULE][SCHEMA]["records"]] == ["b.pdf"]
    assert [r["source_document"] for r in payload[OTHER[0]][OTHER[1]]["records"]] == ["a.pdf"]
    assert moved.routed_to[a.document_id] == OTHER and moved.routed_to[b.document_id] == ROUTE
    assert set(moved.changed_routes) == {ROUTE, OTHER}


@pytest.mark.offline
def test_excluding_a_routed_document_removes_its_records_and_its_route(ctx, upload):
    a = upload("a.pdf", "alfa")
    first = run_pipeline_extraction(ctx, [a.document_id], {a.document_id: ROUTE}, {})
    out = run_pipeline_extraction(ctx, [a.document_id], {a.document_id: None}, first.routed_to)
    assert load_records(ctx, [a.document_id], MODULE, SCHEMA) == [] and a.document_id not in out.routed_to
    assert out.n_tasks == 0


@pytest.mark.offline
def test_pipeline_rejects_a_route_for_a_document_outside_the_workspace(ctx, other_tenant, fakes, upload):
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    with pytest.raises(ExtractionFailed):
        run_pipeline_extraction(ctx, [], {theirs.document_id: ROUTE}, {})
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_progress_callbacks_run_on_the_calling_thread_while_the_model_runs_in_workers(ctx, fakes, upload):
    docs = [upload(f"d{i}.pdf", f"testo {i}") for i in range(3)]
    worker_threads, callback_threads, seen = set(), set(), []
    inner = fakes.extractor

    def tracked(pages, schema_name, **kwargs):
        worker_threads.add(threading.get_ident())
        return inner(pages, schema_name, **kwargs)

    import dataclasses
    routes = {d.document_id: ROUTE for d in docs}
    run_pipeline_extraction(dataclasses.replace(ctx, extract_fn=tracked), list(routes), routes, {},
                            on_task=lambda done, total, doc, schema, err: (callback_threads.add(threading.get_ident()),
                                                                          seen.append(done)))
    assert callback_threads == {threading.get_ident()} and threading.get_ident() not in worker_threads
    assert seen == [1, 2, 3]
