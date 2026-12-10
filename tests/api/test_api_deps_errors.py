"""Identity headers, the tenant gate and the error mapping (ADR 0002)."""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import deps
from api.errors import SERVICE_ERRORS, ApiError, install_error_handlers
from app.services import errors as service_errors
from api_support import REVIEWER


# ----------------------------------------------------------------------------- headers
@pytest.fixture
def probe(base_ctx):
    """A tiny app exposing the context the dependencies build, to see exactly what a service would receive."""
    from api.main import create_app
    app = create_app(lambda: base_ctx)

    @app.get("/_probe")
    def _probe(ctx: deps.Ctx):
        return {"tenant": ctx.tenant_id, "user": ctx.user_id, "reviewer": ctx.reviewer_id}

    @app.get("/_actor")
    def _actor(ctx: deps.ActorCtx):
        return {"tenant": ctx.tenant_id, "reviewer": ctx.reviewer_id}

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.offline
def test_missing_tenant_header_uses_default_tenant(probe):
    assert probe.get("/_probe").json()["tenant"] is None                 # None = the configured default (ADR-012)


@pytest.mark.offline
def test_tenant_header_reaches_the_service_context(probe):
    assert probe.get("/_probe", headers={"X-Tenant-ID": "acme-1"}).json()["tenant"] == "acme-1"


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "   ", "a b", "x" * 65, "t/../x", "tenant;drop"])
def test_blank_or_malformed_tenant_header_is_400_and_never_the_default(probe, value):
    res = probe.get("/_probe", headers={"X-Tenant-ID": value})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_tenant_id"


@pytest.mark.offline
def test_reviewer_header_becomes_audit_identity_and_user(probe):
    body = probe.get("/_probe", headers={"X-Reviewer-ID": "ana@example.org"}).json()
    assert (body["reviewer"], body["user"]) == ("ana@example.org", "ana@example.org")


@pytest.mark.offline
def test_missing_reviewer_stays_blank_and_is_never_defaulted(probe):
    body = probe.get("/_probe").json()
    assert (body["reviewer"], body["user"]) == ("", "")


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "  ", "bad id", "x" * 129])
def test_blank_or_malformed_reviewer_header_is_400(probe, value):
    res = probe.get("/_probe", headers={"X-Reviewer-ID": value})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_reviewer_id"


@pytest.mark.offline
def test_actor_endpoints_require_the_reviewer(probe):
    res = probe.get("/_actor")
    assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer"
    assert probe.get("/_actor", headers=REVIEWER).status_code == 200


@pytest.mark.offline
def test_default_tenant_env_override_is_respected(client, monkeypatch):
    """No header means the configured default tenant, read per request."""
    monkeypatch.setenv("DEFAULT_TENANT_ID", "tenant-b")
    assert client.put("/v1/profile", json={"company_name": "Casa"}, headers=REVIEWER).status_code == 200
    named = client.get("/v1/profile", headers={"X-Tenant-ID": "tenant-b"})
    assert named.json()["company_name"] == "Casa"
    assert client.get("/v1/profile", headers={"X-Tenant-ID": "default"}).json()["company_name"] == ""


# ----------------------------------------------------------------------------- error mapping
EXPECTED = {
    service_errors.AuthenticationFailed: (401, "not_authenticated"),
    service_errors.AccessDenied: (403, "access_denied"),
    service_errors.AuthUnavailable: (503, "auth_unavailable"),
    service_errors.NotFound: (404, "not_found"),
    service_errors.NoDocuments: (404, "no_documents"),
    service_errors.UnreadableDocument: (422, "unreadable_document"),
    service_errors.ExtractionFailed: (422, "extraction_failed"),
    service_errors.UnknownRoute: (422, "unknown_route"),
    service_errors.ReviewRejected: (422, "review_rejected"),
    service_errors.InvalidRecipient: (422, "invalid_recipient"),
    service_errors.AmbiguousDocumentNames: (409, "ambiguous_document_names"),
    service_errors.DocumentIdConflict: (409, "document_id_conflict"),
    service_errors.DeadlineIdConflict: (409, "deadline_id_conflict"),
    service_errors.AnswerFailed: (502, "answer_failed"),
    service_errors.JobsUnavailable: (503, "queue_unavailable"),
}


def _raiser(exc: Exception) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/boom")
    def boom() -> None:
        raise exc

    @app.get("/typed")
    def typed(n: int) -> dict:
        return {"n": n}

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.offline
@pytest.mark.parametrize("error_type,expected", list(EXPECTED.items()), ids=lambda v: getattr(v, "__name__", str(v)))
def test_every_service_error_maps_to_its_status_and_code(error_type, expected):
    res = _raiser(error_type("dettaglio")).get("/boom")
    assert (res.status_code, res.json()["error"]["code"]) == expected
    assert res.json()["error"]["message"] == "dettaglio"


@pytest.mark.offline
def test_dispatch_blocked_is_409_and_lists_the_blockers():
    res = _raiser(service_errors.DispatchBlocked(("nessun destinatario", "canale non configurato"))).get("/boom")
    assert res.status_code == 409 and res.json()["error"]["code"] == "dispatch_blocked"
    assert res.json()["error"]["details"]["blockers"] == ["nessun destinatario", "canale non configurato"]


@pytest.mark.offline
def test_the_table_covers_every_service_error_class():
    mapped = {t for t, _, _ in SERVICE_ERRORS}
    declared = {c for c in vars(service_errors).values()
                if isinstance(c, type) and issubclass(c, Exception) and c is not service_errors.ServiceError}
    assert declared <= mapped, f"unmapped service errors would answer 500: {declared - mapped}"


@pytest.mark.offline
def test_api_error_uses_its_own_status_and_details():
    res = _raiser(ApiError(418, "teapot", "no", {"why": 1})).get("/boom")
    assert res.status_code == 418 and res.json() == {"error": {"code": "teapot", "message": "no", "details": {"why": 1}}}


@pytest.mark.offline
def test_unexpected_exception_is_500_without_traceback_or_message():
    res = _raiser(RuntimeError("secret internal detail /srv/app.py")).get("/boom")
    assert res.status_code == 500 and res.json()["error"]["code"] == "internal_error"
    assert "secret" not in res.text and "Traceback" not in res.text


@pytest.mark.offline
def test_bare_valueerror_from_a_corrupt_row_is_500_not_422():
    res = _raiser(ValueError("Record.fields: expected a mapping")).get("/boom")
    assert res.status_code == 500 and res.json()["error"]["code"] == "internal_error"


@pytest.mark.offline
def test_validation_error_uses_the_error_envelope_without_echoing_the_input():
    res = _raiser(RuntimeError("x")).get("/typed", params={"n": "not-a-number"})
    body = res.json()["error"]
    assert res.status_code == 422 and body["code"] == "validation_error"
    assert body["details"]["problems"][0]["loc"] == ["query", "n"]
    assert "not-a-number" not in res.text


@pytest.mark.offline
def test_unknown_route_and_method_use_the_envelope():
    client = _raiser(RuntimeError("x"))
    missing = client.get("/nope")
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "not_found"
    wrong = client.post("/boom")
    assert wrong.status_code == 405 and wrong.json()["error"]["code"] == "method_not_allowed"


@pytest.mark.offline
def test_unknown_body_field_is_rejected(client):
    res = client.post("/v1/routing/plan", json={"document_ids": ["x"], "surprise": 1})
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"


def _api_error_client(error: ApiError) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/raise")
    def _raise() -> None:
        raise error

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.offline
def test_api_error_without_headers_keeps_its_envelope_and_adds_none():
    res = _api_error_client(ApiError(409, "some_code", "Messaggio.", {"k": 1})).get("/raise")
    assert res.status_code == 409
    assert res.json() == {"error": {"code": "some_code", "message": "Messaggio.", "details": {"k": 1}}}
    assert "retry-after" not in res.headers


@pytest.mark.offline
def test_api_error_with_headers_sends_them_with_the_same_envelope():
    error = ApiError(429, "rate_limited", "Troppe richieste.", {"scope": "caller"}, headers={"Retry-After": "7"})
    res = _api_error_client(error).get("/raise")
    assert res.status_code == 429 and res.headers["Retry-After"] == "7"
    assert res.json()["error"]["code"] == "rate_limited"
