"""Health, catalog and the document lifecycle through HTTP."""
import pytest

from api_support import MODULE, REVIEWER, SCHEMA, tenant_b


# ----------------------------------------------------------------------------- health
@pytest.mark.offline
def test_health_needs_no_tenant_reviewer_or_db(client):
    res = client.get("/health")
    assert res.status_code == 200 and res.json() == {"status": "ok"}


@pytest.mark.offline
def test_ready_reports_database_and_registry(client):
    res = client.get("/health/ready")
    body = res.json()
    assert res.status_code == 200 and body["status"] == "ready" and body["database"] is True
    assert body["modules"] >= 1 and body["schemas"] >= body["modules"]


@pytest.mark.offline
def test_ready_is_503_when_the_database_fails(client, base_ctx, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(base_ctx.repos.documents, "list_documents", boom)
    res = client.get("/health/ready")
    assert res.status_code == 503 and res.json()["status"] == "not_ready" and res.json()["database"] is False


# ----------------------------------------------------------------------------- catalog
@pytest.mark.offline
def test_catalog_lists_every_registry_module_and_schema(client):
    from app.services.catalog import modules
    body = client.get("/v1/catalog/modules").json()
    assert [m["module_id"] for m in body] == [m.module_id for m in modules()]
    registry = {m.module_id: m for m in modules()}
    for entry in body:
        assert [s["name"] for s in entry["schemas"]] == list(registry[entry["module_id"]].schemas)
        for schema in entry["schemas"]:
            expected = list(registry[entry["module_id"]].schemas[schema["name"]].fields)
            assert [f["name"] for f in schema["fields"]] == expected


@pytest.mark.offline
def test_catalog_exposes_no_system_prompt(client):
    from app.services.catalog import modules
    text = client.get("/v1/catalog/modules").text
    assert all(m.system_prompt[:60] not in text for m in modules())
    assert "system_prompt" not in text


@pytest.mark.offline
def test_catalog_module_detail_and_unknown_module(client):
    assert client.get(f"/v1/catalog/modules/{MODULE}").json()["module_id"] == MODULE
    res = client.get("/v1/catalog/modules/nessun_modulo")
    assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"


@pytest.mark.offline
def test_catalog_routes_list_every_module_schema_pair(client):
    routes = client.get("/v1/catalog/routes").json()
    assert any(r["module_id"] == MODULE and r["schema_name"] == SCHEMA for r in routes)
    assert all(r["label"] for r in routes)


# ----------------------------------------------------------------------------- upload
@pytest.mark.offline
def test_upload_returns_document_id_and_counts(upload, client, fakes):
    res = upload("fattura.pdf", "contenuto del documento")
    body = res.json()
    assert res.status_code == 201 and body["name"] == "fattura.pdf" and body["chunks"] == 1 and body["pages"] == 1
    assert {c["document_id"] for c in fakes.index.chunks} == {body["document_id"]}


@pytest.mark.offline
def test_same_file_twice_gives_two_ids(doc):
    assert doc("same.pdf", "identico") != doc("same.pdf", "identico")


@pytest.mark.offline
def test_upload_requires_the_reviewer_header_as_owner(upload, client):
    res = upload(headers={})
    assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer"
    assert client.get("/v1/documents").json() == []


@pytest.mark.offline
def test_upload_path_in_filename_is_reduced_to_the_display_name(upload):
    assert upload("C:\\temp\\dir\\scan.pdf", "x").json()["name"] == "scan.pdf"


@pytest.mark.offline
def test_unreadable_upload_is_422_and_nothing_is_persisted(upload, client, fakes):
    res = upload("rotto.pdf", "ERROR: corrupted pdf")
    assert res.status_code == 422 and res.json()["error"]["code"] == "unreadable_document"
    assert client.get("/v1/documents").json() == [] and fakes.index.chunks == []


@pytest.mark.offline
def test_empty_file_is_422_and_nothing_is_persisted(upload, client):
    res = upload("vuoto.pdf", "")
    assert res.status_code == 422 and res.json()["error"]["code"] == "unreadable_document"
    assert client.get("/v1/documents").json() == []


@pytest.mark.offline
def test_oversize_upload_is_413_and_nothing_is_persisted(upload, client, monkeypatch):
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "10")
    res = upload("grande.pdf", "x" * 11)
    assert res.status_code == 413 and res.json()["error"]["code"] == "payload_too_large"
    assert upload("piccolo.pdf", "x" * 10).status_code == 201
    assert len(client.get("/v1/documents").json()) == 1


@pytest.mark.offline
def test_missing_file_part_is_422(client):
    res = client.post("/v1/documents", headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"


@pytest.mark.offline
def test_embedding_failure_rolls_back_and_is_not_listed(upload, client, fakes):
    fakes.embedder.fail = True
    res = upload("a.pdf", "testo")
    assert res.status_code == 500 and res.json()["error"]["code"] == "internal_error"
    assert client.get("/v1/documents").json() == [] and fakes.index.chunks == []


@pytest.mark.offline
def test_index_failure_rolls_back_the_document_row(upload, client, fakes):
    fakes.index.fail_add = True
    assert upload("a.pdf", "testo").status_code == 500
    assert client.get("/v1/documents").json() == []


# ----------------------------------------------------------------------------- list, get, delete
@pytest.mark.offline
def test_list_is_tenant_scoped_and_oldest_first(doc, client):
    first, second = doc("a.pdf", "a"), doc("b.pdf", "b")
    other = doc("c.pdf", "c", headers=tenant_b())
    assert [d["document_id"] for d in client.get("/v1/documents").json()] == [first, second]
    assert [d["document_id"] for d in client.get("/v1/documents", headers=tenant_b()).json()] == [other]
    item = client.get("/v1/documents").json()[0]
    assert set(item) == {"document_id", "name", "uploaded_at"}                   # no page text, no owner


@pytest.mark.offline
def test_get_document_detail(doc, client):
    document_id = doc("a.pdf", "alfa")
    body = client.get(f"/v1/documents/{document_id}").json()
    assert body == {"document_id": document_id, "name": "a.pdf", "chunks": 1, "pages": 1, "status": "Ready"}


@pytest.mark.offline
def test_get_foreign_tenant_document_is_404(doc, client):
    document_id = doc("a.pdf", "alfa")
    res = client.get(f"/v1/documents/{document_id}", headers=tenant_b())
    assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"
    assert client.get("/v1/documents/inesistente").status_code == 404


@pytest.mark.offline
def test_delete_removes_chunks_and_is_404_afterwards(doc, client, fakes):
    document_id = doc("a.pdf", "alfa")
    assert client.delete(f"/v1/documents/{document_id}", headers=REVIEWER).status_code == 204
    assert fakes.index.chunks == [] and document_id in fakes.index.removed
    assert client.get(f"/v1/documents/{document_id}").status_code == 404
    assert client.delete(f"/v1/documents/{document_id}", headers=REVIEWER).status_code == 404
    assert client.get("/v1/documents").json() == []


@pytest.mark.offline
def test_delete_foreign_tenant_is_404_and_touches_nothing(doc, client, fakes):
    document_id = doc("a.pdf", "alfa")
    res = client.delete(f"/v1/documents/{document_id}", headers=tenant_b())
    assert res.status_code == 404
    assert len(fakes.index.chunks) == 1 and fakes.index.removed == []
    assert client.get(f"/v1/documents/{document_id}").status_code == 200


@pytest.mark.offline
def test_delete_deactivates_the_documents_deadlines(extracted, client):
    ids, _ = extracted
    assert client.post("/v1/deadlines/sync", json={"document_ids": ids}).json()["live_deadlines"] == 2
    client.delete(f"/v1/documents/{ids[0]}", headers=REVIEWER)
    remaining = client.get("/v1/deadlines").json()
    assert [d["source_document_id"] for d in remaining] == [ids[1]]


# ----------------------------------------------------------------------------- real wiring
@pytest.mark.offline
def test_default_composition_root_serves_tenant_reads_without_any_model_or_vector_call():
    """The real `api.main.app` (default context: real repositories and the lazy Gemini / Chroma adapters) answers the
    calls that touch neither, on the isolated database. Entering the client runs the lifespan (`ensure_schema`)."""
    from fastapi.testclient import TestClient

    from api.main import app
    with TestClient(app, raise_server_exceptions=False) as real:
        assert real.get("/health/ready").json()["status"] == "ready"
        assert real.get("/v1/documents").json() == []
        assert real.get("/v1/deadlines", headers={"X-Tenant-ID": "acme"}).json() == []
        assert real.get("/v1/dashboard/kpis").json()["active"] == 0
        assert real.get("/openapi.json").status_code == 200


@pytest.mark.offline
def test_delete_without_a_reviewer_is_400_and_removes_nothing(doc, client, fakes):
    document_id = doc("a.pdf", "alfa")
    res = client.delete(f"/v1/documents/{document_id}")
    assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer"
    assert client.get(f"/v1/documents/{document_id}").status_code == 200
    assert len(fakes.index.chunks) == 1 and fakes.index.removed == []


# ----------------------------------------------------------------------------- upload size, before parsing
def _multipart(content: bytes, boundary: str = "BOUNDARY") -> tuple:
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="big.pdf"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}", **REVIEWER}


@pytest.mark.offline
def test_declared_content_length_over_the_limit_is_413_before_the_body_is_parsed(client, fakes, monkeypatch):
    from starlette import formparsers
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "100")
    monkeypatch.setattr(formparsers.MultiPartParser, "parse",
                        lambda self: pytest.fail("the multipart body was parsed"))
    body, headers = _multipart(b"x" * 40_000)
    res = client.post("/v1/documents", content=body, headers=headers)
    assert res.status_code == 413 and res.json()["error"]["code"] == "payload_too_large"
    assert fakes.embedder.calls == 0 and client.get("/v1/documents").json() == []


@pytest.mark.offline
def test_chunked_body_without_content_length_is_cut_off_at_the_limit(client, fakes, monkeypatch):
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "100")
    body, headers = _multipart(b"y" * 40_000)

    def chunks():
        for start in range(0, len(body), 4096):
            yield body[start:start + 4096]

    res = client.post("/v1/documents", content=chunks(), headers=headers)
    assert res.status_code == 413 and res.json()["error"]["code"] == "payload_too_large"
    assert fakes.embedder.calls == 0


@pytest.mark.offline
def test_the_limit_applies_to_the_file_part_exactly_not_the_whole_body(upload, monkeypatch):
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "1000")
    assert upload("ok.pdf", "z" * 1000).status_code == 201                        # multipart overhead is not counted
    assert upload("big.pdf", "z" * 1001).status_code == 413


@pytest.mark.offline
def test_a_file_part_with_no_reported_size_is_measured_not_assumed_empty():
    import io

    from api.limits import measure
    stream = io.BytesIO(b"x" * 7)
    stream.seek(3)
    assert measure(stream, None) == 7 and stream.tell() == 3                      # real length, position restored
    assert measure(stream, 5) == 5                                                # the parser's size wins when present


@pytest.mark.offline
def test_other_paths_are_not_subject_to_the_upload_cap(client, monkeypatch):
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "1")
    res = client.post("/v1/routing/plan", json={"document_ids": ["x" * 40_000]})
    assert res.status_code != 413
