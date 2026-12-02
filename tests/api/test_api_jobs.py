"""Job endpoints (ADR 0003): 202 + polling over the job use-cases. Real FastAPI app, real SQLite repositories, a manual
queue (the test decides when a job runs), fakes for the model and vector ports. Nothing touches the network."""
import dataclasses
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from api.errors import SERVICE_ERRORS
from api.main import create_app
from api.schemas import JobKindName, JobStatusName
from api_support import MODULE, REVIEWER, SCHEMA, tenant_b
from app.domain.jobs import JobKind, JobStatus
from app.services import jobs as job_service
from app.services.job_queues import InlineJobQueue
from app.storage.connection import connection

ROUTE = {"module_id": MODULE, "schema_name": SCHEMA}


def _rows() -> int:
    with connection() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])


def _staged(tmp_path) -> List[str]:
    root = tmp_path / "staging"
    return [str(p) for p in root.rglob("*.bin")] if root.exists() else []


@pytest.fixture
def submit_ingestion(client: TestClient):
    def _submit(name: str = "a.txt", text: str = "contenuto", headers: Optional[Dict[str, str]] = None):
        return client.post("/v1/jobs/ingestion", files={"file": (name, text.encode("utf-8"), "text/plain")},
                           headers=REVIEWER if headers is None else headers)
    return _submit


@pytest.fixture
def two_docs(doc) -> List[str]:
    return [doc("a.pdf", "alfa"), doc("b.pdf", "beta")]


def _poll(client: TestClient, job_id: str, headers: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    res = client.get(f"/v1/jobs/{job_id}", headers=headers or {})
    assert res.status_code == 200, res.text
    body: Dict[str, Any] = res.json()
    return body


# ----------------------------------------------------------------------------- accepted + polling
@pytest.mark.offline
def test_ingestion_is_accepted_with_202_a_location_and_a_queued_body_and_nothing_is_ingested_yet(
        submit_ingestion, client, job_queue):
    res = submit_ingestion()
    assert res.status_code == 202, res.text
    body = res.json()
    assert res.headers["location"] == f"/v1/jobs/{body['job_id']}"
    assert (body["kind"], body["status"], body["requested_by"]) == ("ingest_document", "queued", "rev-1")
    assert body["progress"] == {"done": 0, "total": 0}
    assert (body["ingestion"], body["extraction"], body["error"]) == (None, None, None)
    assert body["started_at"] is None and body["finished_at"] is None
    assert client.get("/v1/documents").json() == []                      # the work has not run: the request returned at once
    assert [m for m, _ in job_queue.enqueued] == [body["job_id"]]


@pytest.mark.offline
def test_polling_shows_the_ingestion_result_once_the_job_has_run(submit_ingestion, client, job_queue, tmp_path):
    job_id = submit_ingestion("fattura.txt", "alfa beta").json()["job_id"]
    assert _staged(tmp_path)                                              # the bytes wait for the worker
    job_queue.run_next()
    body = _poll(client, job_id)
    assert body["status"] == "succeeded" and body["error"] is None
    assert body["progress"] == {"done": 100, "total": 100}
    assert body["ingestion"]["name"] == "fattura.txt" and body["ingestion"]["chunks"] >= 1
    listed = client.get("/v1/documents").json()
    assert [d["document_id"] for d in listed] == [body["ingestion"]["document_id"]]
    assert _staged(tmp_path) == []


@pytest.mark.offline
def test_manual_extraction_job_equals_the_synchronous_endpoint(client, job_queue, two_docs):
    res = client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE}, headers=REVIEWER)
    assert res.status_code == 202 and res.json()["kind"] == "extract_manual"
    job_queue.run_next()
    job = _poll(client, res.json()["job_id"])
    sync = client.post("/v1/extraction/manual", json={"document_ids": two_docs, **ROUTE}, headers=REVIEWER)
    assert job["status"] == "succeeded" and sync.status_code == 200
    assert job["extraction"] == sync.json()
    assert job["progress"] == {"done": 2, "total": 2}


@pytest.mark.offline
def test_pipeline_job_returns_routed_to_for_the_client_to_pass_back(client, job_queue, two_docs):
    routes = {i: ROUTE for i in two_docs}
    res = client.post("/v1/jobs/extraction/pipeline", json={"document_ids": two_docs, "routes": routes},
                      headers=REVIEWER)
    assert res.status_code == 202 and res.json()["kind"] == "extract_pipeline"
    job_queue.run_next()
    body = _poll(client, res.json()["job_id"])
    assert body["extraction"]["routed_to"] == routes and body["extraction"]["total_records"] == 2


@pytest.mark.offline
def test_a_running_job_reports_its_progress(client, base_ctx, job_queue, two_docs):
    job_id = client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE},
                         headers=REVIEWER).json()["job_id"]
    base_ctx.repos.jobs.claim_running(job_id)
    base_ctx.repos.jobs.update_progress(job_id, 1, 2)
    body = _poll(client, job_id)
    assert body["status"] == "running" and body["progress"] == {"done": 1, "total": 2}
    assert body["started_at"] and body["finished_at"] is None


@pytest.mark.offline
def test_a_failed_job_is_still_a_200_with_its_error_inside(submit_ingestion, client, job_queue):
    job_id = submit_ingestion("rotto.txt", "ERROR: file rotto").json()["job_id"]
    job_queue.run_next()
    body = _poll(client, job_id)
    assert body["status"] == "failed" and body["ingestion"] is None and body["extraction"] is None
    assert body["error"]["code"] == "unreadable_document" and "file rotto" in body["error"]["message"]
    assert body["finished_at"]


@pytest.mark.offline
def test_an_unexpected_failure_never_leaks_its_message(submit_ingestion, client, job_queue, fakes):
    fakes.embedder.fail = True
    job_id = submit_ingestion().json()["job_id"]
    job_queue.run_next()
    res = client.get(f"/v1/jobs/{job_id}")
    assert res.json()["error"] == {"code": "internal_error", "message": "Errore interno."}
    assert "embedding service down" not in res.text


@pytest.mark.offline
def test_a_worker_that_died_is_reported_as_worker_lost(client, base_ctx, two_docs):
    job_id = client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE},
                         headers=REVIEWER).json()["job_id"]
    base_ctx.repos.jobs.claim_running(job_id)
    with connection() as conn:                                            # age the heartbeat instead of waiting
        conn.execute("UPDATE jobs SET heartbeat_at = '2020-01-01T00:00:00.000000+00:00' WHERE id = ?", (job_id,))
    body = client.get(f"/v1/jobs/{job_id}").json()
    assert body["status"] == "failed" and body["error"]["code"] == "worker_lost"


@pytest.mark.offline
def test_list_is_newest_first_and_limited_and_the_limit_is_validated(client, job_queue, two_docs):
    ids = [client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE},
                       headers=REVIEWER).json()["job_id"] for _ in range(3)]
    listed = client.get("/v1/jobs").json()
    assert [j["job_id"] for j in listed] == list(reversed(ids))
    assert [j["job_id"] for j in client.get("/v1/jobs?limit=2").json()] == list(reversed(ids))[:2]
    for bad in ("0", "101", "abc", "-1"):
        res = client.get(f"/v1/jobs?limit={bad}")
        assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"


@pytest.mark.offline
def test_any_reviewer_of_the_tenant_can_read_its_jobs_and_none_is_needed_to_read(client, job_queue, two_docs):
    job_id = client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE},
                         headers=REVIEWER).json()["job_id"]
    assert _poll(client, job_id, {"X-Reviewer-ID": "someone-else"})["requested_by"] == "rev-1"
    assert _poll(client, job_id)["job_id"] == job_id


# ----------------------------------------------------------------------------- tenancy
@pytest.mark.offline
def test_another_tenant_gets_404_for_a_job_and_an_empty_list(submit_ingestion, client, job_queue):
    job_id = submit_ingestion().json()["job_id"]
    res = client.get(f"/v1/jobs/{job_id}", headers=tenant_b())
    assert res.status_code == 404 and res.json()["error"]["code"] == "not_found"
    assert client.get("/v1/jobs", headers=tenant_b()).json() == []
    assert [j["job_id"] for j in client.get("/v1/jobs").json()] == [job_id]


@pytest.mark.offline
def test_a_job_runs_in_the_tenant_that_submitted_it(client, job_queue):
    res = client.post("/v1/jobs/ingestion", files={"file": ("t.txt", b"alfa", "text/plain")}, headers=tenant_b())
    assert res.status_code == 202
    job_queue.run_next()
    body = _poll(client, res.json()["job_id"], tenant_b())
    assert body["status"] == "succeeded"
    assert client.get("/v1/documents").json() == []                      # the default tenant sees nothing
    assert [d["document_id"] for d in client.get("/v1/documents", headers=tenant_b()).json()] == [
        body["ingestion"]["document_id"]]


@pytest.mark.offline
def test_another_tenants_documents_cannot_be_used_in_a_job(client, job_queue, two_docs):
    for path, body in (("/v1/jobs/extraction/manual", {"document_ids": two_docs, **ROUTE}),
                       ("/v1/jobs/extraction/pipeline", {"document_ids": two_docs,
                                                         "routes": {i: ROUTE for i in two_docs}})):
        res = client.post(path, json=body, headers=tenant_b())
        assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents"
    assert _rows() == 0 and job_queue.enqueued == []


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "a/b", "x" * 65])
def test_a_bad_tenant_header_is_400_on_every_job_route(client, value):
    headers = {"X-Tenant-ID": value, **REVIEWER}
    assert client.get("/v1/jobs", headers=headers).status_code == 400
    assert client.get("/v1/jobs/abc", headers=headers).status_code == 400
    assert client.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"x")}, headers=headers).status_code == 400


# ----------------------------------------------------------------------------- refusals leave nothing behind
@pytest.mark.offline
def test_every_submit_needs_a_reviewer_and_creates_nothing_without_one(client, job_queue, two_docs, tmp_path):
    attempts = [
        client.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"x")}),
        client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE}),
        client.post("/v1/jobs/extraction/pipeline", json={"document_ids": two_docs, "routes": {two_docs[0]: ROUTE}}),
    ]
    assert [(r.status_code, r.json()["error"]["code"]) for r in attempts] == [(400, "missing_reviewer")] * 3
    assert _rows() == 0 and job_queue.enqueued == [] and _staged(tmp_path) == []


@pytest.mark.offline
@pytest.mark.parametrize("path,body", [
    ("/v1/jobs/extraction/manual", {"document_ids": [], "module_id": MODULE, "schema_name": SCHEMA}),
    ("/v1/jobs/extraction/pipeline", {"document_ids": [], "routes": {}}),
    ("/v1/jobs/extraction/manual", {"document_ids": ["x"], "module_id": MODULE, "schema_name": SCHEMA, "extra": 1}),
    ("/v1/jobs/extraction/manual", {"document_ids": ["x"], "module_id": " ", "schema_name": SCHEMA}),
])
def test_a_malformed_request_is_422_and_creates_nothing(client, job_queue, path, body):
    res = client.post(path, json=body, headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"
    assert _rows() == 0 and job_queue.enqueued == []


@pytest.mark.offline
def test_an_unknown_route_or_a_document_outside_the_request_is_422_and_creates_nothing(client, job_queue, two_docs):
    bad_route = {"module_id": "nessun_modulo", "schema_name": SCHEMA}
    res = client.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **bad_route}, headers=REVIEWER)
    assert (res.status_code, res.json()["error"]["code"]) == (422, "extraction_failed")
    res = client.post("/v1/jobs/extraction/pipeline",
                      json={"document_ids": two_docs, "routes": {two_docs[0]: bad_route}}, headers=REVIEWER)
    assert (res.status_code, res.json()["error"]["code"]) == (422, "extraction_failed")
    res = client.post("/v1/jobs/extraction/pipeline",
                      json={"document_ids": [two_docs[0]], "routes": {two_docs[1]: ROUTE}}, headers=REVIEWER)
    assert (res.status_code, res.json()["error"]["code"]) == (422, "extraction_failed")
    assert _rows() == 0 and job_queue.enqueued == []


@pytest.mark.offline
def test_an_unknown_or_malformed_job_id_is_404_not_500(client):
    for job_id in ("00000000-0000-4000-8000-000000000000", "not-a-uuid", "..%2F..%2Fetc", "x" * 300):
        res = client.get(f"/v1/jobs/{job_id}")
        assert res.status_code == 404 and res.json()["error"]["code"] == "not_found", job_id


@pytest.mark.offline
def test_an_empty_upload_is_422_and_creates_nothing(client, job_queue, tmp_path):
    res = client.post("/v1/jobs/ingestion", files={"file": ("vuoto.txt", b"", "text/plain")}, headers=REVIEWER)
    assert (res.status_code, res.json()["error"]["code"]) == (422, "unreadable_document")
    assert _rows() == 0 and _staged(tmp_path) == []


@pytest.mark.offline
def test_a_missing_file_part_is_422_and_creates_nothing(client):
    res = client.post("/v1/jobs/ingestion", headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"
    assert _rows() == 0


def _multipart(content: bytes, boundary: str = "BOUNDARY"):
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="big.pdf"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n").encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}", **REVIEWER}


@pytest.mark.offline
def test_oversize_upload_is_413_by_declared_length_and_by_chunks_and_creates_nothing(client, job_queue, monkeypatch,
                                                                                   tmp_path):
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "100")
    body, headers = _multipart(b"x" * 40_000)
    declared = client.post("/v1/jobs/ingestion", content=body, headers=headers)

    def chunks():
        for start in range(0, len(body), 4096):
            yield body[start:start + 4096]

    chunked = client.post("/v1/jobs/ingestion", content=chunks(), headers=headers)
    for res in (declared, chunked):
        assert res.status_code == 413 and res.json()["error"]["code"] == "payload_too_large"
    small_over_the_exact_limit = client.post("/v1/jobs/ingestion", headers=REVIEWER,
                                             files={"file": ("a.txt", b"z" * 101, "text/plain")})
    assert small_over_the_exact_limit.status_code == 413              # the exact check inside the endpoint
    assert _rows() == 0 and job_queue.enqueued == [] and _staged(tmp_path) == []


@pytest.mark.offline
def test_the_size_middleware_covers_the_job_upload_path_before_the_body_is_parsed(client, monkeypatch):
    from starlette import formparsers
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "100")
    monkeypatch.setattr(formparsers.MultiPartParser, "parse", lambda self: pytest.fail("the body was parsed"))
    body, headers = _multipart(b"x" * 40_000)
    res = client.post("/v1/jobs/ingestion", content=body, headers=headers)
    assert res.status_code == 413 and res.json()["error"]["code"] == "payload_too_large"
    assert _rows() == 0


@pytest.mark.offline
def test_the_document_upload_limit_still_applies_to_the_synchronous_endpoint(client, monkeypatch):
    monkeypatch.setenv("API_MAX_UPLOAD_BYTES", "100")
    body, headers = _multipart(b"x" * 40_000)
    assert client.post("/v1/documents", content=body, headers=headers).status_code == 413


@pytest.mark.offline
def test_a_queue_that_is_down_is_503_the_job_is_failed_and_the_bytes_are_gone(client, job_queue, tmp_path):
    job_queue.fail_with = RuntimeError("redis connection refused")
    res = client.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"x")}, headers=REVIEWER)
    assert (res.status_code, res.json()["error"]["code"]) == (503, "queue_unavailable")
    assert "redis" not in res.text
    (row,) = client.get("/v1/jobs").json()
    assert row["status"] == "failed" and row["error"]["code"] == "queue_unavailable"
    assert _staged(tmp_path) == []


@pytest.mark.offline
def test_without_a_configured_queue_every_submit_is_503_and_creates_nothing(base_ctx, two_docs):
    bare = TestClient(create_app(lambda: dataclasses.replace(base_ctx, jobs=None)), raise_server_exceptions=False)
    attempts = [
        bare.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"x")}, headers=REVIEWER),
        bare.post("/v1/jobs/extraction/manual", json={"document_ids": two_docs, **ROUTE}, headers=REVIEWER),
    ]
    assert [(r.status_code, r.json()["error"]["code"]) for r in attempts] == [(503, "queue_unavailable")] * 2
    assert _rows() == 0


@pytest.mark.offline
def test_with_the_sync_backend_the_job_is_already_finished_when_the_202_arrives(base_ctx):
    holder: List[Any] = []
    queue = InlineJobQueue(lambda: holder[0], threaded=False)
    context = dataclasses.replace(base_ctx, jobs=queue)
    holder.append(context)
    sync_client = TestClient(create_app(lambda: context), raise_server_exceptions=False)
    res = sync_client.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"alfa", "text/plain")}, headers=REVIEWER)
    assert res.status_code == 202 and res.json()["status"] == "succeeded"
    assert res.json()["ingestion"]["name"] == "a.txt"


# ----------------------------------------------------------------------------- contract pins
@pytest.mark.offline
def test_the_synchronous_endpoints_keep_their_contract(upload, client, two_docs):
    assert upload("x.pdf", "testo").status_code == 201
    res = client.post("/v1/extraction/manual", json={"document_ids": two_docs, **ROUTE}, headers=REVIEWER)
    assert res.status_code == 200


@pytest.mark.offline
def test_openapi_declares_202_for_the_three_submits(client):
    paths = client.get("/openapi.json").json()["paths"]
    for path in ("/v1/jobs/ingestion", "/v1/jobs/extraction/manual", "/v1/jobs/extraction/pipeline"):
        assert "202" in paths[path]["post"]["responses"], path
    assert "get" in paths["/v1/jobs/{job_id}"] and "get" in paths["/v1/jobs"]


@pytest.mark.offline
def test_job_literals_equal_the_domain_enums():
    from typing import get_args
    assert set(get_args(JobStatusName)) == {s.value for s in JobStatus}
    assert set(get_args(JobKindName)) == {k.value for k in JobKind}


@pytest.mark.offline
def test_the_job_error_codes_are_the_api_error_codes():
    api_codes = {t: code for t, _status, code in SERVICE_ERRORS}
    for error_type, code in job_service.ERROR_CODES:
        assert api_codes.get(error_type) == code, error_type.__name__
