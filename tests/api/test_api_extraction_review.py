"""Routing preview, extraction, review and the audit trail through HTTP."""
import pytest

from api_support import MODULE, REVIEWER, SCHEMA, tenant_b

ROUTE = {"module_id": MODULE, "schema_name": SCHEMA}


def _manual(client, ids, headers=None, module=MODULE, schema=SCHEMA):
    return client.post("/v1/extraction/manual", json={"document_ids": ids, "module_id": module, "schema_name": schema},
                       headers=headers or {})


def _grid(client, ids, headers=None):
    return client.post("/v1/review/grid", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA},
                       headers=headers or {})


def _save(client, ids, rows, headers=REVIEWER, version=None):
    """Saves `rows` with the grid version read now (pass `version` to simulate a grid read earlier)."""
    version = version or _grid(client, ids).json()["version"]
    return client.put("/v1/review", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA,
                                          "version": version, "rows": rows}, headers=headers)


def _events(client, document_id, headers=None, **params):
    return client.get(f"/v1/documents/{document_id}/audit-events", params=params, headers=headers or {})


# ----------------------------------------------------------------------------- routing plan
@pytest.mark.offline
def test_routing_plan_is_keyed_by_document_id(doc, client):
    a, b = doc("a.pdf", "alfa"), doc("b.pdf", "beta")
    res = client.post("/v1/routing/plan", json={"document_ids": [a, b]})
    assert res.status_code == 200
    decisions = res.json()["decisions"]
    assert [d["document_id"] for d in decisions] == [a, b]
    assert [d["document"] for d in decisions] == ["a.pdf", "b.pdf"]
    assert all(set(d) == {"document_id", "document", "route", "score", "runner_up", "reason"} for d in decisions)


@pytest.mark.offline
def test_routing_duplicate_display_names_is_409(doc, client):
    ids = [doc("dup.pdf", "uno"), doc("dup.pdf", "due")]
    res = client.post("/v1/routing/plan", json={"document_ids": ids})
    assert res.status_code == 409 and res.json()["error"]["code"] == "ambiguous_document_names"


@pytest.mark.offline
def test_routing_plan_scope_rules(doc, client):
    a = doc("a.pdf", "alfa")
    assert client.post("/v1/routing/plan", json={"document_ids": []}).status_code == 422
    foreign = client.post("/v1/routing/plan", json={"document_ids": [a]}, headers=tenant_b())
    assert foreign.status_code == 404 and foreign.json()["error"]["code"] == "no_documents"


# ----------------------------------------------------------------------------- manual extraction
@pytest.mark.offline
def test_manual_extraction_returns_outcome_and_persists(extracted, client):
    ids, res = extracted
    assert res.json() == {"n_tasks": 2, "total_records": 2, "errors": {}, "changed_routes": [ROUTE], "routed_to": {}}
    rows = _grid(client, ids).json()["rows"]
    assert [r["source_document"] for r in rows] == ["a.pdf", "b.pdf"]


@pytest.mark.offline
@pytest.mark.parametrize("module,schema", [("nessun_modulo", SCHEMA), (MODULE, "nessuno_schema")])
def test_unknown_module_or_schema_is_422_and_extractor_not_called(doc, client, fakes, module, schema):
    a = doc("a.pdf", "alfa")
    res = _manual(client, [a], module=module, schema=schema)
    assert res.status_code == 422 and res.json()["error"]["code"] == "extraction_failed"
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_empty_document_ids_is_422_not_everything(doc, client, fakes):
    doc("a.pdf", "alfa")
    res = _manual(client, [])
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_ids_of_other_tenant_give_404_no_documents_and_no_model_call(doc, client, fakes):
    a = doc("a.pdf", "alfa")
    res = _manual(client, [a], headers=tenant_b())
    assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents"
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_a_failing_document_is_reported_and_does_not_stop_the_batch(doc, client, fakes):
    ids = [doc("a.pdf", "alfa"), doc("b.pdf", "beta")]
    fakes.extractor.fail_for["a.pdf"] = "modello non disponibile"
    body = _manual(client, ids).json()
    assert body["errors"] == {"a.pdf": "modello non disponibile"} and body["total_records"] == 1
    assert [r["source_document"] for r in _grid(client, ids).json()["rows"]] == ["b.pdf"]


@pytest.mark.offline
def test_extractor_record_without_document_id_fails_that_document_and_is_not_stored(doc, client, fakes):
    ids = [doc("a.pdf", "alfa")]
    fakes.extractor.drop_id = True
    body = _manual(client, ids).json()
    assert body["total_records"] == 0 and list(body["errors"]) == ["a.pdf"]
    assert _grid(client, ids).json()["rows"] == []


@pytest.mark.offline
def test_reextract_discarding_edits_without_reviewer_is_422_and_stored_values_stay(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    assert _save(client, ids, rows).status_code == 200
    res = _manual(client, ids)                                                   # no X-Reviewer-ID
    assert res.status_code == 422 and res.json()["error"]["code"] == "review_rejected"
    assert _grid(client, ids).json()["rows"][0]["corso_descrizione"] == "Antincendio"
    again = _manual(client, ids, headers=REVIEWER)                                # with a reviewer: audited, allowed
    assert again.status_code == 200
    reasons = [e["reason"] for e in _events(client, ids[0]).json()]
    assert reasons == [None, "reextracted"]


# ----------------------------------------------------------------------------- pipeline
@pytest.mark.offline
def test_pipeline_extracts_echoes_routed_to_and_is_idempotent(doc, client):
    ids = [doc("a.pdf", "alfa")]
    body = {"document_ids": ids, "routes": {ids[0]: ROUTE}}
    first = client.post("/v1/extraction/pipeline", json=body).json()
    assert first["n_tasks"] == 1 and first["total_records"] == 1 and first["routed_to"] == {ids[0]: ROUTE}
    second = client.post("/v1/extraction/pipeline", json={**body, "routed_to": first["routed_to"]}).json()
    assert second["n_tasks"] == 0 and second["routed_to"] == {ids[0]: ROUTE}


@pytest.mark.offline
def test_pipeline_changed_route_evicts_the_old_result(doc, client):
    from app.services.routing import list_route_options
    other = next(o for o in list_route_options() if o.route != (MODULE, SCHEMA))
    other_ref = {"module_id": other.module_id, "schema_name": other.schema_name}
    ids = [doc("a.pdf", "alfa")]
    first = client.post("/v1/extraction/pipeline", json={"document_ids": ids, "routes": {ids[0]: ROUTE}}).json()
    moved = client.post("/v1/extraction/pipeline", json={
        "document_ids": ids, "routes": {ids[0]: other_ref}, "routed_to": first["routed_to"]}).json()
    assert moved["routed_to"] == {ids[0]: other_ref}
    assert ROUTE in moved["changed_routes"] and other_ref in moved["changed_routes"]
    assert _grid(client, ids).json()["rows"] == []                                # nothing left under the old route


@pytest.mark.offline
def test_pipeline_excluded_document_is_not_extracted(doc, client, fakes):
    ids = [doc("a.pdf", "alfa")]
    body = client.post("/v1/extraction/pipeline", json={"document_ids": ids, "routes": {ids[0]: None}}).json()
    assert body["n_tasks"] == 0 and body["routed_to"] == {} and fakes.extractor.calls == []


@pytest.mark.offline
def test_pipeline_unknown_route_is_422_and_nothing_is_called(doc, client, fakes):
    ids = [doc("a.pdf", "alfa")]
    bad = {"module_id": "nessun_modulo", "schema_name": SCHEMA}
    res = client.post("/v1/extraction/pipeline", json={"document_ids": ids, "routes": {ids[0]: bad}})
    assert res.status_code == 422 and res.json()["error"]["code"] == "extraction_failed"
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_pipeline_route_for_a_document_outside_the_tenant_is_422(doc, client, fakes):
    a = doc("a.pdf", "alfa")
    res = client.post("/v1/extraction/pipeline", json={"document_ids": [a], "routes": {a: ROUTE}}, headers=tenant_b())
    assert res.status_code == 422 and res.json()["error"]["code"] == "extraction_failed"
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_pipeline_route_naming_a_document_not_in_the_scope_is_422(doc, client):
    a, b = doc("a.pdf", "alfa"), doc("b.pdf", "beta")
    res = client.post("/v1/extraction/pipeline", json={"document_ids": [a], "routes": {b: ROUTE}})
    assert res.status_code == 422 and res.json()["error"]["code"] == "extraction_failed"


# ----------------------------------------------------------------------------- review
@pytest.mark.offline
def test_grid_roundtrip_has_the_hidden_row_id_and_schema_columns(extracted, client):
    ids, _ = extracted
    body = _grid(client, ids).json()
    assert body["columns"][:3] == ["_rid", "source_document", "source_page"]
    assert [r["_rid"] for r in body["rows"]] == ["0", "1"]
    assert list(body["rows"][0]) == body["columns"]
    assert len(body["version"]) == 64 and body["version"] == _grid(client, ids).json()["version"]


@pytest.mark.offline
def test_grid_of_foreign_documents_is_404(extracted, client):
    ids, _ = extracted
    res = _grid(client, ids, headers=tenant_b())
    assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents"


@pytest.mark.offline
def test_save_edit_marks_edited_and_writes_one_audit_event_with_the_reviewer(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    res = _save(client, ids, rows)
    assert res.json() == {"changed": True, "saved_documents": 1, "events": 1}
    (event,) = _events(client, ids[0]).json()
    assert event["field_name"] == "corso_descrizione" and event["reviewer_id"] == "rev-1"
    assert event["old_value"]["status"] == "EXTRACTED" and event["new_value"]["status"] == "EDITED"
    assert event["new_value"]["normalized_value"] == "Antincendio" and event["record_key"] == "p1-r1"
    assert _grid(client, ids).json()["rows"][0]["corso_descrizione"] == "Antincendio"
    assert _events(client, ids[1]).json() == []


@pytest.mark.offline
def test_unchanged_grid_writes_no_event(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    assert _save(client, ids, rows).json() == {"changed": False, "saved_documents": 0, "events": 0}
    assert _events(client, ids[0]).json() == []


@pytest.mark.offline
def test_missing_reviewer_is_400_and_nothing_is_written(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    res = _save(client, ids, rows, headers={})
    assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer"
    assert _events(client, ids[0]).json() == []
    assert _grid(client, ids).json()["rows"][0]["corso_descrizione"] != "Antincendio"


@pytest.mark.offline
def test_added_row_with_unknown_document_is_422_and_nothing_is_written(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    rows.append({"source_document": "fantasma.pdf", "nominativo_dipendente": "X"})
    res = _save(client, ids, rows)
    assert res.status_code == 422 and res.json()["error"]["code"] == "review_rejected"
    assert _events(client, ids[0]).json() == []


@pytest.mark.offline
def test_added_row_is_audited_as_row_added_and_takes_the_document_identity(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows.append({"source_document": "a.pdf", "nominativo_dipendente": "Anna Bianchi"})
    assert _save(client, ids, rows).json()["saved_documents"] == 1
    assert {e["reason"] for e in _events(client, ids[0]).json()} == {"row_added"}
    assert [r["nominativo_dipendente"] for r in _grid(client, ids).json()["rows"]].count("Anna Bianchi") == 1


@pytest.mark.offline
def test_deleted_row_is_audited_as_row_deleted(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"][1:]                                  # drop a.pdf's row
    assert _save(client, ids, rows).json()["saved_documents"] == 1
    events = _events(client, ids[0]).json()
    assert events and {e["reason"] for e in events} == {"row_deleted"}
    assert {e["new_value"]["status"] for e in events} == {"MISSING"}
    assert [r["source_document"] for r in _grid(client, ids).json()["rows"]] == ["b.pdf"]


@pytest.mark.offline
def test_review_never_accepts_a_status_or_an_unknown_column(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["status"] = "EXTRACTED"
    res = _save(client, ids, rows)
    assert res.status_code == 422 and res.json()["error"]["code"] == "review_rejected"
    top = client.put("/v1/review", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA,
                                         "version": "x", "rows": [], "status": "EDITED"}, headers=REVIEWER)
    assert top.status_code == 422 and top.json()["error"]["code"] == "validation_error"


@pytest.mark.offline
def test_a_partial_existing_row_is_refused_not_blanked(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    del rows[0]["corso_descrizione"]
    res = _save(client, ids, rows)
    assert res.status_code == 422 and res.json()["error"]["code"] == "review_rejected"
    assert _events(client, ids[0]).json() == []


@pytest.mark.offline
def test_cells_are_not_coerced(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = 42
    assert _save(client, ids, rows).status_code == 422


@pytest.mark.offline
def test_save_with_unknown_module_is_422(extracted, client):
    ids, _ = extracted
    res = client.put("/v1/review", json={"document_ids": ids, "module_id": "nessuno", "schema_name": SCHEMA,
                                         "version": "x", "rows": []}, headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "review_rejected"


# ----------------------------------------------------------------------------- audit trail
@pytest.mark.offline
def test_audit_events_are_oldest_first_and_filterable(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    _save(client, ids, rows)
    rows[0]["nominativo_dipendente"] = "Luigi Verdi"
    _save(client, ids, rows)
    events = _events(client, ids[0]).json()
    assert [e["field_name"] for e in events] == ["corso_descrizione", "nominativo_dipendente"]
    assert [e["reviewed_at"] for e in events] == sorted(e["reviewed_at"] for e in events)
    assert len(_events(client, ids[0], record_key="p1-r1").json()) == 2
    assert _events(client, ids[0], schema_name="altro").json() == []


@pytest.mark.offline
def test_audit_events_are_tenant_scoped(extracted, client):
    ids, _ = extracted
    res = _events(client, ids[0], headers=tenant_b())
    assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"
    assert _events(client, "mai-esistito").status_code == 404


@pytest.mark.offline
def test_audit_events_survive_document_removal(extracted, client):
    ids, _ = extracted
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    _save(client, ids, rows)
    assert client.delete(f"/v1/documents/{ids[0]}", headers=REVIEWER).status_code == 204
    assert [e["field_name"] for e in _events(client, ids[0]).json()] == ["corso_descrizione"]


# ----------------------------------------------------------------------------- stale grid
@pytest.mark.offline
def test_stale_grid_is_409_and_nothing_is_written(extracted, client):
    ids, _ = extracted
    mine = _grid(client, ids).json()                                              # reviewer 1 reads the grid ...
    other = _grid(client, ids).json()["rows"]
    other[0]["corso_descrizione"] = "Primo soccorso"
    assert _save(client, ids, other, headers={"X-Reviewer-ID": "rev-2"}).json()["changed"] is True   # ... rev-2 saves
    mine["rows"][0]["corso_descrizione"] = "Antincendio"
    res = _save(client, ids, mine["rows"], version=mine["version"])
    assert res.status_code == 409 and res.json()["error"]["code"] == "stale_grid"
    assert [e["reviewer_id"] for e in _events(client, ids[0]).json()] == ["rev-2"]
    assert _grid(client, ids).json()["rows"][0]["corso_descrizione"] == "Primo soccorso"


@pytest.mark.offline
def test_stale_grid_after_a_reextraction_is_409(extracted, client, fakes):
    ids, _ = extracted
    grid = _grid(client, ids).json()
    fakes.extractor.due["a.pdf"] = "2027-05-05"                                   # re-extraction changes record 0
    assert _manual(client, ids, headers=REVIEWER).status_code == 200
    grid["rows"][0]["corso_descrizione"] = "Antincendio"
    res = _save(client, ids, grid["rows"], version=grid["version"])
    assert res.status_code == 409 and res.json()["error"]["code"] == "stale_grid"


@pytest.mark.offline
def test_save_without_a_version_is_422(extracted, client):
    ids, _ = extracted
    res = client.put("/v1/review", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA,
                                         "rows": _grid(client, ids).json()["rows"]}, headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"


@pytest.mark.offline
def test_the_version_follows_the_stored_records(extracted, client):
    ids, _ = extracted
    before = _grid(client, ids).json()["version"]
    rows = _grid(client, ids).json()["rows"]
    rows[0]["corso_descrizione"] = "Antincendio"
    _save(client, ids, rows)
    assert _grid(client, ids).json()["version"] != before
