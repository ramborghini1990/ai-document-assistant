"""Child records through the review endpoints (ADR 0016): additive `children` on the grid and on the save body."""
from types import SimpleNamespace

import pytest

from api_support import REVIEWER, UploadLoader, tenant_b
from child_support import PERMIT_ROUTE, PERMIT_SET, PermitExtractor
from fakes_support import FakeAnswers, FakeEmbedder, FakeIndex

MODULE, SCHEMA = PERMIT_ROUTE
BODY = {"module_id": MODULE, "schema_name": SCHEMA}
COLUMNS = ["_rid", "_cid", "source_document", "source_page", "testo", "scadenza_testo", "scadenza", "responsabile"]


@pytest.fixture
def fakes() -> SimpleNamespace:
    """Overrides the fixture of conftest.py: the model fake returns a permit with two conditions."""
    return SimpleNamespace(loader=UploadLoader(), embedder=FakeEmbedder(), index=FakeIndex(), answers=FakeAnswers(),
                           extractor=PermitExtractor())


@pytest.fixture
def permit(client, doc):
    ids = [doc("a.pdf", "alfa")]
    res = client.post("/v1/extraction/manual", json={"document_ids": ids, **BODY}, headers=REVIEWER)
    assert res.status_code == 200, res.text
    return ids


def _grid(client, ids):
    return client.post("/v1/review/grid", json={"document_ids": ids, **BODY}).json()


def _put(client, ids, rows, children=None, version=None, headers=REVIEWER):
    body = {"document_ids": ids, **BODY, "version": version or _grid(client, ids)["version"], "rows": rows}
    if children is not None:
        body["children"] = children
    return client.put("/v1/review", json=body, headers=headers)


@pytest.mark.offline
def test_grid_carries_the_child_grids_with_their_columns(permit, client):
    body = _grid(client, permit)
    child = body["children"][PERMIT_SET]
    assert child["columns"] == COLUMNS
    assert [(r["_rid"], r["_cid"], r["testo"]) for r in child["rows"]] == [
        ("0", "c1", "Installare il misuratore"), ("0", "c2", "Inviare il piano")]
    assert child["rows"][1]["scadenza"] == "" and child["rows"][1]["scadenza_testo"] == "entro 90 giorni dal rilascio"
    assert "prescrizioni_con_scadenza" not in body["columns"]                       # no blob column on the record grid


@pytest.mark.offline
def test_grid_of_a_flat_schema_has_no_children(client, doc):
    ids = [doc("a.pdf", "alfa")]
    res = client.post("/v1/review/grid", json={"document_ids": ids, "module_id": "iso_14001",
                                               "schema_name": "personnel_training"})
    assert res.status_code == 200 and res.json()["children"] == {}


@pytest.mark.offline
def test_the_child_grid_of_a_schema_without_rows_still_lists_its_columns(client, doc):
    ids = [doc("a.pdf", "alfa")]                                                   # uploaded, not extracted
    child = _grid(client, ids)["children"][PERMIT_SET]
    assert child["columns"] == COLUMNS and child["rows"] == []


@pytest.mark.offline
def test_save_child_edit_persists_and_writes_one_audit_event(permit, client):
    body = _grid(client, permit)
    rows, child_rows = body["rows"], body["children"][PERMIT_SET]["rows"]
    child_rows[1]["scadenza"] = "15/05/2027"
    res = _put(client, permit, rows, {PERMIT_SET: child_rows}, body["version"])
    assert res.status_code == 200 and res.json() == {"changed": True, "saved_documents": 1, "events": 1}
    events = client.get(f"/v1/documents/{permit[0]}/audit-events").json()
    assert [(e["field_name"], e["reviewer_id"], e["record_key"]) for e in events] == [
        (f"{PERMIT_SET}[c2].scadenza", "rev-1", "p1-r1")]
    assert events[0]["new_value"] == {"raw_value": "15/05/2027", "normalized_value": "2027-05-15", "status": "EDITED"}
    again = _grid(client, permit)["children"][PERMIT_SET]["rows"]
    assert again[1]["scadenza"] == "2027-05-15" and again[0]["scadenza"] == "2026-12-31"


@pytest.mark.offline
def test_save_without_children_keeps_them_and_the_grid_version_follows_them(permit, client):
    body = _grid(client, permit)
    rows = body["rows"]
    rows[0]["ente_rilascio"] = "Regione Piemonte"
    assert _put(client, permit, rows, None, body["version"]).status_code == 200
    after = _grid(client, permit)
    assert [r["testo"] for r in after["children"][PERMIT_SET]["rows"]] == ["Installare il misuratore", "Inviare il piano"]
    child_rows = after["children"][PERMIT_SET]["rows"]
    child_rows[0]["responsabile"] = "Ing. Verdi"
    assert _put(client, permit, after["rows"], {PERMIT_SET: child_rows}, after["version"]).status_code == 200
    assert _grid(client, permit)["version"] != after["version"]


@pytest.mark.offline
def test_a_row_without_cid_adds_a_child_and_a_missing_row_removes_one(permit, client):
    body = _grid(client, permit)
    child_rows = [body["children"][PERMIT_SET]["rows"][0], {"_rid": "0", "testo": "Aggiunta", "scadenza": "2028-01-31"}]
    res = _put(client, permit, body["rows"], {PERMIT_SET: child_rows}, body["version"])
    assert res.status_code == 200 and res.json()["changed"] is True
    texts = [r["testo"] for r in _grid(client, permit)["children"][PERMIT_SET]["rows"]]
    assert texts == ["Installare il misuratore", "Aggiunta"]
    reasons = {e["reason"] for e in client.get(f"/v1/documents/{permit[0]}/audit-events").json()}
    assert reasons == {"child_added", "child_deleted"}


@pytest.mark.offline
def test_a_stale_version_is_409_for_a_child_save_too(permit, client):
    old = _grid(client, permit)
    rows = old["rows"]
    rows[0]["ente_rilascio"] = "Regione"
    assert _put(client, permit, rows, None, old["version"]).status_code == 200
    child_rows = old["children"][PERMIT_SET]["rows"]
    child_rows[0]["testo"] = "Cambiato"
    res = _put(client, permit, old["rows"], {PERMIT_SET: child_rows}, old["version"])
    assert res.status_code == 409 and res.json()["error"]["code"] == "stale_grid"


@pytest.mark.offline
def test_bad_child_input_is_rejected_and_nothing_is_written(permit, client):
    body = _grid(client, permit)
    rows, child_rows = body["rows"], body["children"][PERMIT_SET]["rows"]
    for children in ({"altro": child_rows},
                     {PERMIT_SET: [{**child_rows[0], "x": "1"}]},                              # unknown column
                     {PERMIT_SET: [{k: v for k, v in child_rows[0].items() if k != "testo"}]},  # missing column
                     {PERMIT_SET: [{**child_rows[0], "_cid": "zz"}]},                          # unknown child
                     {PERMIT_SET: [{**child_rows[0], "_rid": "9"}]}):                          # no such record
        res = _put(client, permit, rows, children, body["version"])
        assert res.status_code == 422 and res.json()["error"]["code"] == "review_rejected", children
    assert client.get(f"/v1/documents/{permit[0]}/audit-events").json() == []


@pytest.mark.offline
def test_child_cells_must_be_text_and_the_body_takes_no_unknown_keys(permit, client):
    body = _grid(client, permit)
    child_rows = body["children"][PERMIT_SET]["rows"]
    child_rows[0]["scadenza"] = 20261231
    assert _put(client, permit, body["rows"], {PERMIT_SET: child_rows}, body["version"]).status_code == 422
    res = client.put("/v1/review", json={"document_ids": permit, **BODY, "version": body["version"],
                                         "rows": body["rows"], "surprise": 1}, headers=REVIEWER)
    assert res.status_code == 422


@pytest.mark.offline
def test_a_child_save_needs_a_reviewer_like_any_review_write(permit, client):
    body = _grid(client, permit)
    child_rows = body["children"][PERMIT_SET]["rows"]
    child_rows[0]["testo"] = "Cambiato"
    res = _put(client, permit, body["rows"], {PERMIT_SET: child_rows}, body["version"], headers={})
    assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer"


@pytest.mark.offline
def test_another_tenant_can_neither_read_nor_edit_the_child_grids(permit, client):
    body = _grid(client, permit)
    foreign = client.post("/v1/review/grid", json={"document_ids": permit, **BODY}, headers=tenant_b())
    assert foreign.status_code == 404 and foreign.json()["error"]["code"] == "no_documents"
    child_rows = body["children"][PERMIT_SET]["rows"]
    child_rows[0]["testo"] = "Cambiato"
    res = _put(client, permit, body["rows"], {PERMIT_SET: child_rows}, body["version"],
               headers={**REVIEWER, **tenant_b()})
    assert res.status_code == 404
    assert _grid(client, permit)["children"][PERMIT_SET]["rows"][0]["testo"] == "Installare il misuratore"
