"""Deadlines, dashboard KPIs and the Excel / Word exports through HTTP."""
import io

import pytest

from api_support import MODULE, REVIEWER, SCHEMA, tenant_b


def _sync(client, ids, headers=None):
    return client.post("/v1/deadlines/sync", json={"document_ids": ids}, headers=headers or {})


def _extract(client, ids, headers):
    res = client.post("/v1/extraction/manual", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA},
                      headers=headers)
    assert res.status_code == 200, res.text


# ----------------------------------------------------------------------------- deadlines
@pytest.mark.offline
def test_sync_creates_tenant_scoped_deadlines(extracted, client, doc):
    ids, _ = extracted
    other = doc("t.pdf", "altro", headers=tenant_b())
    _extract(client, [other], tenant_b())
    assert _sync(client, ids).json() == {"live_deadlines": 2}
    assert _sync(client, [other], tenant_b()).json() == {"live_deadlines": 1}
    mine = client.get("/v1/deadlines").json()
    assert {d["source_document_id"] for d in mine} == set(ids)
    assert {d["source_document_id"] for d in client.get("/v1/deadlines", headers=tenant_b()).json()} == {other}
    first = mine[0]
    assert set(first) == {"deadline_id", "module_id", "schema_name", "field_name", "description", "due_date",
                          "thresholds", "active", "created_at", "source_document", "source_page",
                          "source_document_id"}
    assert first["thresholds"] == [60, 30, 15] and first["active"] is True


@pytest.mark.offline
def test_sync_empty_ids_is_422_and_deactivates_nothing(extracted, client):
    ids, _ = extracted
    _sync(client, ids)
    assert _sync(client, []).status_code == 422
    assert len(client.get("/v1/deadlines").json()) == 2


@pytest.mark.offline
def test_sync_of_foreign_ids_is_404_and_changes_nothing(extracted, client):
    ids, _ = extracted
    _sync(client, ids)
    res = _sync(client, ids, tenant_b())
    assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents"
    assert len(client.get("/v1/deadlines").json()) == 2


@pytest.mark.offline
def test_sync_after_a_review_edit_follows_the_stored_records(extracted, client):
    ids, _ = extracted
    _sync(client, ids)
    grid = client.post("/v1/review/grid", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA}
                       ).json()
    rows = grid["rows"]
    rows[0]["data_scadenza_rinnovo"] = "2027-03-15"
    client.put("/v1/review", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA,
                                   "version": grid["version"], "rows": rows}, headers=REVIEWER)
    assert _sync(client, ids).json()["live_deadlines"] == 2
    due = {d["source_document"]: d["due_date"] for d in client.get("/v1/deadlines").json()}
    assert due["a.pdf"] == "2027-03-15" and due["b.pdf"] == "2027-01-31"


@pytest.mark.offline
def test_deadline_id_conflict_is_409(extracted, client, base_ctx, monkeypatch):
    from app.services.errors import DeadlineIdConflict

    def conflict(*a, **k):
        raise DeadlineIdConflict("owned by another tenant")

    monkeypatch.setattr(base_ctx.repos.deadlines, "sync_documents", conflict)
    res = _sync(client, extracted[0])
    assert res.status_code == 409 and res.json()["error"]["code"] == "deadline_id_conflict"


@pytest.mark.offline
def test_records_that_keep_changing_make_the_sync_409(extracted, client, base_ctx, monkeypatch):
    from app.storage.errors import ResultConflict

    def outdated(*a, **k):
        raise ResultConflict("changed")

    monkeypatch.setattr(base_ctx.repos.deadlines, "sync_documents", outdated)
    res = _sync(client, extracted[0])
    assert res.status_code == 409 and res.json()["error"]["code"] == "stale_grid"


@pytest.mark.offline
def test_clear_registry_needs_a_reviewer_and_only_touches_its_own_tenant(extracted, client, doc):
    ids, _ = extracted
    other = doc("t.pdf", "altro", headers=tenant_b())
    _extract(client, [other], tenant_b())
    _sync(client, ids)
    _sync(client, [other], tenant_b())
    refused = client.delete("/v1/deadlines")
    assert refused.status_code == 400 and len(client.get("/v1/deadlines").json()) == 2
    assert client.delete("/v1/deadlines", headers=REVIEWER).json() == {"deactivated": 2}
    assert client.get("/v1/deadlines").json() == []
    assert len(client.get("/v1/deadlines", headers=tenant_b()).json()) == 1


# ----------------------------------------------------------------------------- dashboard
@pytest.mark.offline
def test_kpis_overdue_and_soon_use_the_injected_today(doc, client, fakes):
    fakes.extractor.due = {"a.pdf": "2026-12-10", "b.pdf": "2026-11-01", "c.pdf": "2027-06-30"}   # today = 2026-12-02
    ids = [doc("a.pdf", "a"), doc("b.pdf", "b"), doc("c.pdf", "c")]
    _extract(client, ids, REVIEWER)
    _sync(client, ids)
    body = client.get("/v1/dashboard/kpis").json()
    assert (body["active"], body["overdue"], body["due_soon"]) == (3, 1, 1)
    assert [d["due_date"] for d in body["deadlines"]] == ["2026-11-01", "2026-12-10", "2027-06-30"]


@pytest.mark.offline
def test_kpis_are_tenant_scoped(extracted, client):
    ids, _ = extracted
    _sync(client, ids)
    assert client.get("/v1/dashboard/kpis").json()["active"] == 2
    assert client.get("/v1/dashboard/kpis", headers=tenant_b()).json() == {
        "active": 0, "overdue": 0, "due_soon": 0, "deadlines": []}


# ----------------------------------------------------------------------------- reports
def _xlsx_text(content: bytes) -> str:
    from openpyxl import load_workbook
    book = load_workbook(io.BytesIO(content))
    return "\n".join(str(c.value) for sheet in book for row in sheet.iter_rows() for c in row if c.value is not None)


def _docx_text(content: bytes) -> str:
    from docx import Document
    document = Document(io.BytesIO(content))
    cells = [c.text for t in document.tables for row in t.rows for c in row.cells]
    return "\n".join([p.text for p in document.paragraphs] + cells)


@pytest.mark.offline
def test_module_report_xlsx_opens_with_openpyxl_and_is_named(extracted, client):
    ids, _ = extracted
    res = client.post(f"/v1/reports/module/{MODULE}", json={"document_ids": ids})
    assert res.status_code == 200
    assert res.headers["content-type"] == \
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert res.headers["content-disposition"].startswith('attachment; filename="') \
        and res.headers["content-disposition"].endswith('_20261202_103000.xlsx"')
    text = _xlsx_text(res.content)
    assert "a.pdf" in text and "b.pdf" in text


@pytest.mark.offline
def test_module_report_docx_opens_with_python_docx(extracted, client):
    ids, _ = extracted
    res = client.post(f"/v1/reports/module/{MODULE}", params={"format": "docx"}, json={"document_ids": ids})
    assert res.status_code == 200 and res.headers["content-type"].endswith("wordprocessingml.document")
    assert res.headers["content-disposition"].endswith('.docx"')
    assert "a.pdf" in _docx_text(res.content)


@pytest.mark.offline
def test_report_is_scoped_to_the_given_document_ids_only(extracted, client):
    ids, _ = extracted
    text = _xlsx_text(client.post(f"/v1/reports/module/{MODULE}", json={"document_ids": [ids[0]]}).content)
    assert "a.pdf" in text and "b.pdf" not in text


@pytest.mark.offline
def test_module_report_honours_selected_fields(extracted, client):
    ids, _ = extracted
    res = client.post(f"/v1/reports/module/{MODULE}", json={
        "document_ids": ids, "selected_fields": {SCHEMA: ["corso_descrizione"]}})
    assert res.status_code == 200 and "Primo Soccorso" in _xlsx_text(res.content)


@pytest.mark.offline
def test_platform_report_xlsx_and_docx_share_the_snapshot_timestamp(extracted, client):
    ids, _ = extracted
    body = {"document_ids": ids, "preferred_module": MODULE,
            "routes": {ids[0]: {"module_id": MODULE, "schema_name": SCHEMA}, ids[1]: None}}
    xlsx = client.post("/v1/reports/platform", json=body)
    docx = client.post("/v1/reports/platform", params={"format": "docx"}, json=body)
    assert xlsx.status_code == docx.status_code == 200
    assert xlsx.headers["content-disposition"].startswith('attachment; filename="PLATFORM_20261202_103000')
    assert docx.headers["content-disposition"].endswith('_20261202_103000.docx"')
    assert "a.pdf" in _xlsx_text(xlsx.content) and "a.pdf" in _docx_text(docx.content)


@pytest.mark.offline
def test_platform_report_with_no_routes_is_allowed(extracted, client):
    ids, _ = extracted
    assert client.post("/v1/reports/platform", json={"document_ids": ids, "preferred_module": MODULE}
                       ).status_code == 200


@pytest.mark.offline
def test_bad_report_format_is_422(extracted, client):
    ids, _ = extracted
    res = client.post(f"/v1/reports/module/{MODULE}", params={"format": "pdf"}, json={"document_ids": ids})
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"


@pytest.mark.offline
def test_report_unknown_module_is_404_and_empty_ids_is_422(extracted, client):
    ids, _ = extracted
    assert client.post("/v1/reports/module/nessuno", json={"document_ids": ids}).status_code == 404
    assert client.post("/v1/reports/platform", json={"document_ids": ids, "preferred_module": "nessuno"}
                       ).status_code == 404
    assert client.post(f"/v1/reports/module/{MODULE}", json={"document_ids": []}).status_code == 422


@pytest.mark.offline
def test_report_of_foreign_tenant_documents_is_404(doc, client):
    other = doc("t.pdf", "altro", headers=tenant_b())
    res = client.post(f"/v1/reports/module/{MODULE}", json={"document_ids": [other]})   # default tenant asks
    assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents"


@pytest.mark.offline
def test_another_tenant_gets_its_own_report_and_404_for_foreign_documents(extracted, doc, client):
    ids, _ = extracted
    client.put("/v1/profile", json={"company_name": "Azienda di casa"}, headers=REVIEWER)
    client.put("/v1/profile", json={"company_name": "Azienda estranea"}, headers=tenant_b())
    for path, body in ((f"/v1/reports/module/{MODULE}", {"document_ids": ids}),
                       ("/v1/reports/platform", {"document_ids": ids, "preferred_module": MODULE})):
        res = client.post(path, json=body, headers=tenant_b())
        assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents", path
    theirs = doc("t.pdf", "altro", headers=tenant_b())
    res = client.post("/v1/reports/platform", json={"document_ids": [theirs, *ids], "preferred_module": MODULE},
                      headers=tenant_b())
    text = _xlsx_text(res.content)
    assert res.status_code == 200 and "t.pdf" in text and "Azienda estranea" in text
    assert "a.pdf" not in text and "Azienda di casa" not in text


@pytest.mark.offline
def test_report_filename_is_sanitised(extracted, client, monkeypatch):
    from app.services import reports as reports_service
    from app.services.results import ModuleExports
    monkeypatch.setattr(reports_service, "build_module_exports",
                        lambda *a, **k: ModuleExports(xlsx=b"x", docx=b"d", prefix='bad"/..\\name'))
    ids, _ = extracted
    res = client.post(f"/v1/reports/module/{MODULE}", json={"document_ids": ids})
    header = res.headers["content-disposition"]
    assert '"/' not in header and "\\" not in header and header.count('"') == 2
