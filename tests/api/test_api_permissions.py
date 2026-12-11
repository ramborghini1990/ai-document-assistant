"""Role-based permissions on `/v1` (ADR 0009). The table below lists every operation: a new endpoint fails the first
test until it is added here with the permission it needs. What each role holds is pinned in `tests/test_domain_auth.py`."""
import pytest

from api_support import MODULE, SCHEMA
from app.domain.auth import ROLE_PERMISSIONS, Role
from app.domain.auth import Permission as P
from app.storage.connection import connection
from auth_support import bearer

OPERATIONS = {
    ("GET", "/v1/catalog/modules"): P.READ,
    ("GET", "/v1/catalog/modules/{module_id}"): P.READ,
    ("GET", "/v1/catalog/routes"): P.READ,
    ("POST", "/v1/documents"): P.DOCUMENTS_WRITE,
    ("GET", "/v1/documents"): P.READ,
    ("GET", "/v1/documents/{document_id}"): P.READ,
    ("DELETE", "/v1/documents/{document_id}"): P.DOCUMENTS_DELETE,
    ("GET", "/v1/documents/{document_id}/audit-events"): P.AUDIT_READ,
    ("POST", "/v1/routing/plan"): P.READ,
    ("POST", "/v1/extraction/manual"): P.EXTRACTION_RUN,
    ("POST", "/v1/extraction/pipeline"): P.EXTRACTION_RUN,
    ("POST", "/v1/jobs/ingestion"): P.DOCUMENTS_WRITE,
    ("POST", "/v1/jobs/extraction/manual"): P.EXTRACTION_RUN,
    ("POST", "/v1/jobs/extraction/pipeline"): P.EXTRACTION_RUN,
    ("GET", "/v1/jobs"): P.READ,
    ("GET", "/v1/jobs/{job_id}"): P.READ,
    ("POST", "/v1/review/grid"): P.READ,
    ("PUT", "/v1/review"): P.REVIEW_WRITE,
    ("POST", "/v1/reports/module/{module_id}"): P.REPORTS_EXPORT,
    ("POST", "/v1/reports/platform"): P.REPORTS_EXPORT,
    ("GET", "/v1/deadlines"): P.READ,
    ("POST", "/v1/deadlines/sync"): P.EXTRACTION_RUN,
    ("DELETE", "/v1/deadlines"): P.DEADLINES_CLEAR,
    ("GET", "/v1/dashboard/kpis"): P.READ,
    ("GET", "/v1/alerts/channels"): P.ALERTS_READ,
    ("GET", "/v1/alerts/recipients"): P.ALERTS_READ,
    ("POST", "/v1/alerts/recipients"): P.RECIPIENTS_MANAGE,
    ("DELETE", "/v1/alerts/recipients/{recipient_id}"): P.RECIPIENTS_MANAGE,
    ("DELETE", "/v1/alerts/recipients"): P.RECIPIENTS_MANAGE,
    ("GET", "/v1/alerts/readiness"): P.ALERTS_READ,
    ("POST", "/v1/alerts/dispatch"): P.ALERTS_READ,           # the dry run (default); a live send is tested below
    ("POST", "/v1/chat/conversations"): P.CHAT_USE,
    ("GET", "/v1/chat/conversations/{conversation_id}"): P.CHAT_USE,
    ("POST", "/v1/chat/ask"): P.CHAT_USE,
    ("GET", "/v1/profile"): P.READ,
    ("PUT", "/v1/profile"): P.PROFILE_WRITE,
    ("POST", "/v1/privacy/export"): P.PRIVACY_MANAGE,
    ("POST", "/v1/privacy/erasure"): P.PRIVACY_MANAGE,
}


def _call(client, method, path, headers):
    for name in ("module_id", "document_id", "job_id", "recipient_id", "conversation_id"):
        path = path.replace("{" + name + "}", "x")
    return client.request(method, path, headers=headers)


def _count(table):
    with connection() as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


@pytest.mark.offline
def test_every_v1_operation_is_listed_in_the_permission_table(client):
    paths = client.get("/openapi.json").json()["paths"]
    found = {(method.upper(), path) for path, operations in paths.items() if path.startswith("/v1")
             for method in operations}
    assert found == set(OPERATIONS)


@pytest.mark.offline
def test_every_v1_operation_without_a_token_is_401(jwt_mode, client):
    answers = {op: _call(client, *op, headers={}).status_code for op in OPERATIONS}
    assert {op: status for op, status in answers.items() if status != 401} == {}


@pytest.mark.offline
@pytest.mark.parametrize("role", list(Role), ids=lambda r: r.value)
def test_each_role_is_allowed_exactly_its_operations(jwt_mode, client, role):
    """Requests carry no body, so an allowed call stops at validation or "not found"; a refused one is a 403 first."""
    headers = bearer(role=role.value)
    wrong = {}
    for operation, permission in OPERATIONS.items():
        res = _call(client, *operation, headers=headers)
        allowed = permission in ROLE_PERMISSIONS[role]
        refused = res.status_code == 403 and res.json()["error"]["code"] == "access_denied"
        if refused == allowed or res.status_code == 401 or res.status_code >= 500:
            wrong[operation] = res.status_code
    assert wrong == {}


@pytest.mark.offline
def test_header_mode_refuses_no_operation_for_lack_of_a_role(client):
    answers = {op: _call(client, *op, headers={}).status_code for op in OPERATIONS}
    assert {op: status for op, status in answers.items() if status in (401, 403)} == {}


@pytest.mark.offline
def test_a_refused_write_changes_nothing_and_creates_no_user(jwt_mode, client, fakes):
    viewer = bearer(sub="vera", role="viewer")
    users = _count("users")
    upload = client.post("/v1/documents", files={"file": ("a.txt", b"alfa", "text/plain")}, headers=viewer)
    profile = client.put("/v1/profile", json={"company_name": "Casa"}, headers=viewer)
    chat = client.post("/v1/chat/conversations", headers=viewer)
    recipient = client.post("/v1/alerts/recipients", json={"channel": "email", "address": "a@example.org"},
                            headers=viewer)
    assert [r.status_code for r in (upload, profile, chat, recipient)] == [403] * 4
    assert _count("users") == users and fakes.index.chunks == []
    admin = bearer()
    assert client.get("/v1/documents", headers=admin).json() == []
    assert client.get("/v1/profile", headers=admin).json()["company_name"] == ""
    assert client.get("/v1/alerts/recipients", headers=admin).json() == []


@pytest.mark.offline
def test_refused_upload_stages_no_file_and_creates_no_job(jwt_mode, client, job_queue, tmp_path):
    res = client.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"alfa", "text/plain")},
                      headers=bearer(role="auditor"))
    assert res.status_code == 403
    assert _count("jobs") == 0 and job_queue.enqueued == [] and not list((tmp_path / "staging").rglob("*.bin"))


@pytest.mark.offline
def test_a_role_without_extraction_cannot_make_the_model_run(jwt_mode, client, fakes):
    rsga, auditor = bearer(role="rsga"), bearer(role="auditor")
    document_id = client.post("/v1/documents", files={"file": ("a.txt", b"alfa", "text/plain")},
                              headers=rsga).json()["document_id"]
    body = {"document_ids": [document_id], "module_id": MODULE, "schema_name": SCHEMA}
    assert client.post("/v1/extraction/manual", json=body, headers=auditor).status_code == 403
    assert fakes.extractor.calls == []
    assert client.delete(f"/v1/documents/{document_id}", headers=auditor).status_code == 403
    assert len(client.get("/v1/documents", headers=auditor).json()) == 1


@pytest.mark.offline
@pytest.mark.parametrize("query", ["dry_run=false", "dry_run=0", "dry_run=no", "dry_run=true&dry_run=false"])
def test_auditor_can_dry_run_but_not_dispatch_live(jwt_mode, client, query):
    auditor = bearer(role="auditor")
    assert client.post("/v1/alerts/dispatch", headers=auditor).json()["dry_run"] is True
    res = client.post(f"/v1/alerts/dispatch?{query}", headers=auditor)
    assert res.status_code == 403 and res.json()["error"]["code"] == "access_denied"
    allowed = client.post(f"/v1/alerts/dispatch?{query}", headers=bearer(role="rsga"))
    assert allowed.status_code == 409 and allowed.json()["error"]["code"] == "dispatch_blocked"
    assert _count("alert_log") == 0


@pytest.mark.offline
def test_viewer_can_neither_dry_run_nor_dispatch_live(jwt_mode, client):
    viewer = bearer(role="viewer")
    assert client.post("/v1/alerts/dispatch", headers=viewer).status_code == 403
    assert client.post("/v1/alerts/dispatch?dry_run=false", headers=viewer).status_code == 403
