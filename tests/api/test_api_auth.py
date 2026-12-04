"""Authentication of `/v1` (ADR 0009): the opt-in header mode and verified bearer tokens."""
import pytest
from fastapi.testclient import TestClient

import api.main
from api import deps
from api.main import create_app
from api_support import MODULE, REVIEWER, SCHEMA
from auth_support import bearer, rsa_key, token

ROUTE = {"module_id": MODULE, "schema_name": SCHEMA}
ANA = {"sub": "ana", "tenant_id": "acme", "role": "rsga"}


def _upload(client, headers, name="a.pdf", text="alfa", path="/v1/documents"):
    return client.post(path, files={"file": (name, text.encode("utf-8"), "text/plain")}, headers=headers)


def _error(res):
    return res.status_code, res.json()["error"]["code"]


@pytest.fixture
def probe(base_ctx):
    app = create_app(lambda: base_ctx)

    @app.get("/_probe")
    def _probe(ctx: deps.Ctx):
        return {"tenant": ctx.tenant_id, "user": ctx.user_id, "reviewer": ctx.reviewer_id}

    return TestClient(app, raise_server_exceptions=False)


# ----------------------------------------------------------------------------- header mode: behaviour kept from ADR 0002
@pytest.mark.offline
def test_header_mode_keeps_extraction_and_sync_usable_without_a_reviewer(client, doc):
    ids = [doc("a.pdf", "alfa")]
    extracted = client.post("/v1/extraction/manual",
                            json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA})
    assert extracted.status_code == 200, extracted.text
    synced = client.post("/v1/deadlines/sync", json={"document_ids": ids})
    assert synced.status_code == 200, synced.text


@pytest.mark.offline
def test_header_mode_still_requires_the_reviewer_for_actor_endpoints(client):
    for method, path, body in (("PUT", "/v1/profile", {"company_name": "Casa"}),
                               ("DELETE", "/v1/deadlines", None),
                               ("POST", "/v1/chat/conversations", None)):
        res = client.request(method, path, json=body)
        assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer", path
    assert client.get("/v1/profile").json()["company_name"] == ""
    assert client.put("/v1/profile", json={"company_name": "Casa"}, headers=REVIEWER).status_code == 200


@pytest.mark.offline
def test_header_mode_never_reads_identity_from_a_bearer_token(probe):
    """A gateway in front of header mode may forward its own Authorization header: it identifies nobody here."""
    body = probe.get("/_probe", headers=bearer(**ANA)).json()
    assert body == {"tenant": None, "user": "", "reviewer": ""}


# ----------------------------------------------------------------------------- jwt mode
@pytest.mark.offline
def test_token_tenant_and_subject_reach_the_service_context(jwt_mode, probe):
    res = probe.get("/_probe", headers=bearer(**ANA))
    assert res.json() == {"tenant": "acme", "user": "ana", "reviewer": "ana"}


@pytest.mark.offline
@pytest.mark.parametrize("authorization", [None, "", "Bearer", "Bearer ", "Basic YW5hOnB3", "token-without-scheme",
                                           "Bearer not-a-token"])
def test_missing_malformed_or_non_bearer_authorization_is_401_with_challenge(jwt_mode, client, authorization):
    headers = {} if authorization is None else {"Authorization": authorization}
    res = client.get("/v1/documents", headers=headers)
    assert _error(res) == (401, "not_authenticated")
    assert res.headers["www-authenticate"] == "Bearer"


@pytest.mark.offline
@pytest.mark.parametrize("changes", [{"exp": 1000}, {"aud": "other"}, {"iss": "https://other.example.test"},
                                     {"key": rsa_key("intruder")}])
def test_a_token_that_does_not_verify_is_401(jwt_mode, client, changes):
    assert _error(client.get("/v1/documents", headers=bearer(**changes))) == (401, "not_authenticated")


@pytest.mark.offline
@pytest.mark.parametrize("changes", [{"tenant_id": ...}, {"tenant_id": ""}, {"role": ...}, {"role": "guest"}])
def test_a_token_without_a_usable_tenant_or_role_is_403_and_never_the_default(jwt_mode, client, changes):
    assert _error(client.get("/v1/documents", headers=bearer(**changes))) == (403, "access_denied")


@pytest.mark.offline
@pytest.mark.parametrize("header", ["X-Tenant-ID", "X-Reviewer-ID"])
@pytest.mark.parametrize("value", ["acme", "default", ""])
def test_identity_headers_are_rejected_in_jwt_mode(jwt_mode, client, header, value):
    res = client.put("/v1/profile", json={"company_name": "Casa"}, headers={**bearer(), header: value})
    assert _error(res) == (400, "identity_header_not_allowed")
    assert client.get("/v1/profile", headers=bearer()).json()["company_name"] == ""


@pytest.mark.offline
def test_identity_headers_without_a_token_are_401(jwt_mode, client):
    assert _error(client.put("/v1/profile", json={"company_name": "Casa"}, headers=REVIEWER)) \
        == (401, "not_authenticated")


@pytest.mark.offline
def test_static_tenant_serves_a_token_without_tenant_claim(jwt_mode, monkeypatch, probe):
    monkeypatch.setenv("AUTH_STATIC_TENANT_ID", "casa")
    assert probe.get("/_probe", headers=bearer(tenant_id=...)).json()["tenant"] == "casa"


@pytest.mark.offline
def test_token_of_tenant_a_cannot_read_or_change_tenant_b(jwt_mode, client):
    mine = bearer(**ANA)
    theirs = bearer(sub="bea", tenant_id="other", role="admin")
    document_id = _upload(client, mine).json()["document_id"]
    assert client.get("/v1/documents", headers=theirs).json() == []
    assert client.get(f"/v1/documents/{document_id}", headers=theirs).status_code == 404
    assert client.delete(f"/v1/documents/{document_id}", headers=theirs).status_code == 404
    res = client.post("/v1/extraction/manual", json={"document_ids": [document_id], **ROUTE}, headers=theirs)
    assert _error(res) == (404, "no_documents")
    assert [d["document_id"] for d in client.get("/v1/documents", headers=mine).json()] == [document_id]


@pytest.mark.offline
def test_job_runs_as_the_token_subject(jwt_mode, client, base_ctx, job_queue):
    mine = bearer(**ANA)
    res = _upload(client, mine, path="/v1/jobs/ingestion")
    assert res.status_code == 202 and res.json()["requested_by"] == "ana"
    job_queue.run_next()
    done = client.get(f"/v1/jobs/{res.json()['job_id']}", headers=mine).json()
    assert done["status"] == "succeeded", done
    stored = base_ctx.repos.documents.get(done["ingestion"]["document_id"], tenant_id="acme")
    assert stored is not None and stored.user_id == "ana"


@pytest.mark.offline
def test_review_audit_event_records_the_token_subject(jwt_mode, client):
    mine = bearer(**ANA)
    ids = [_upload(client, mine).json()["document_id"]]
    scope = {"document_ids": ids, **ROUTE}
    assert client.post("/v1/extraction/manual", json=scope, headers=mine).status_code == 200
    grid = client.post("/v1/review/grid", json=scope, headers=mine).json()
    grid["rows"][0]["corso_descrizione"] = "Antincendio"
    saved = client.put("/v1/review", json={**scope, "version": grid["version"], "rows": grid["rows"]}, headers=mine)
    assert saved.status_code == 200, saved.text
    events = client.get(f"/v1/documents/{ids[0]}/audit-events", headers=mine).json()
    assert {e["reviewer_id"] for e in events} == {"ana"}


@pytest.mark.offline
def test_conversation_of_another_subject_is_not_found(jwt_mode, client):
    mine = bearer(**ANA)
    created = client.post("/v1/chat/conversations", headers=mine)
    assert created.status_code == 201, created.text
    path = f"/v1/chat/conversations/{created.json()['conversation_id']}"
    assert client.get(path, headers=mine).status_code == 200
    assert client.get(path, headers=bearer(**{**ANA, "sub": "bruno"})).status_code == 404


@pytest.mark.offline
def test_health_and_openapi_need_no_token(jwt_mode, client):
    for path in ("/health", "/health/ready", "/openapi.json"):
        assert client.get(path).status_code == 200, path


@pytest.mark.offline
def test_unreachable_keys_answer_503_and_never_allow(jwt_mode, monkeypatch, client):
    monkeypatch.delenv("AUTH_PUBLIC_KEY_FILE")
    monkeypatch.setenv("AUTH_JWKS_URL", "http://127.0.0.1:1/certs")           # nothing listens on port 1
    res = client.get("/v1/documents", headers={"Authorization": f"Bearer {token(kid='k1')}"})
    assert _error(res) == (503, "auth_unavailable")


@pytest.mark.offline
def test_token_and_claims_never_appear_in_logs_or_error_bodies(jwt_mode, client, caplog):
    caplog.set_level("DEBUG")
    for changes in ({"role": "private-role"}, {"aud": "private-audience"}, {"sub": "private subject"}):
        value = token(**changes)
        res = client.get("/v1/documents", headers={"Authorization": f"Bearer {value}"})
        assert res.status_code in (401, 403)
        assert value not in res.text + caplog.text and "private" not in res.text + caplog.text


# ----------------------------------------------------------------------------- startup
@pytest.fixture
def no_database(monkeypatch):
    touched = []
    monkeypatch.setattr(api.main, "ensure_schema", lambda: touched.append("schema"))
    monkeypatch.setattr(api.main, "open_database_pool", lambda: touched.append("pool"))
    monkeypatch.setattr(api.main, "shutdown_context", lambda context: None)
    return touched


def _start(base_ctx):
    with TestClient(create_app(lambda: base_ctx)):
        pass


@pytest.mark.offline
def test_unset_auth_mode_without_jwt_settings_stops_startup(monkeypatch, no_database, base_ctx):
    monkeypatch.delenv("AUTH_MODE")
    with pytest.raises(ValueError, match="AUTH_ISSUER"):
        _start(base_ctx)
    assert no_database == []                                      # refused before the database is touched


@pytest.mark.offline
def test_header_mode_with_database_url_stops_startup(monkeypatch, no_database, base_ctx):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app@db.invalid:5432/app")
    with pytest.raises(ValueError, match="AUTH_MODE=headers"):
        _start(base_ctx)
    assert no_database == []


@pytest.mark.offline
def test_a_half_configured_api_serves_nothing(monkeypatch, base_ctx):
    """Without the startup hook (some servers skip it) the first request fails too: nobody is let in."""
    monkeypatch.delenv("AUTH_MODE")
    client = TestClient(create_app(lambda: base_ctx), raise_server_exceptions=False)
    assert client.get("/v1/documents").status_code == 500
    assert client.get("/v1/documents", headers=bearer()).status_code == 500


@pytest.mark.offline
def test_jwt_mode_starts_with_complete_settings(jwt_mode, no_database, base_ctx):
    _start(base_ctx)
    assert no_database == ["schema", "pool"]
