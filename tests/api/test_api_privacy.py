"""`/v1/privacy` (ADR 0020): admin only, tenant scoped, nothing guessed, and a receipt that says what stays."""
import pytest

from api_support import REVIEWER, tenant_b
from app.domain.auth import Role
from app.domain.privacy import RETAINED, SubjectKind, subject_alias
from app.storage.connection import connection
from auth_support import bearer
from privacy_support import KEY, seed_recipient, seed_user

ADMIN = REVIEWER                                     # header mode: the caller is an admin
EXPORT, ERASURE = "/v1/privacy/export", "/v1/privacy/erasure"


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("ERASURE_KEY", KEY.decode())


def _count(table):
    with connection() as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def _user_body(subject="ana", kind="user", **extra):
    return {"kind": kind, "subject": subject, **extra}


# ----------------------------------------------------------------------------- export
@pytest.mark.offline
def test_export_a_user(client, base_ctx):
    seed_user(base_ctx.repos, "default", "ana", messages=2)
    res = client.post(EXPORT, json=_user_body(), headers=ADMIN)
    assert res.status_code == 200
    body = res.json()
    assert body["kind"] == "user" and body["candidates"] == []
    assert {n: len(r) for n, r in body["sections"].items() if r} == {
        "documents": 1, "conversations": 1, "messages": 2, "review_events": 1, "jobs": 1}


@pytest.mark.offline
def test_export_a_recipient(client, base_ctx):
    seed_recipient(base_ctx.repos, "default")
    res = client.post(EXPORT, json=_user_body("mario@example.org", "recipient", channel="email"), headers=ADMIN)
    assert res.status_code == 200 and len(res.json()["sections"]["alert_outbox"]) == 2
    assert all("claim_token" not in row for row in res.json()["sections"]["alert_outbox"])


@pytest.mark.offline
def test_export_a_text_reports_places_and_not_the_text(client, upload):
    document = upload("corso.pdf", "Attestato di Mario Rossi").json()["document_id"]
    res = client.post(EXPORT, json=_user_body("mario rossi", "text", document_ids=[document]), headers=ADMIN)
    assert res.status_code == 200
    assert [(c["source"], c["location"]) for c in res.json()["candidates"]] == [("document_pages", "page 1")]
    assert "Attestato" not in res.text and "Rossi" not in res.text           # places, never the page text


@pytest.mark.offline
def test_the_export_never_returns_another_tenants_rows(client, base_ctx):
    seed_user(base_ctx.repos, "default", "ana")
    other = client.post(EXPORT, json=_user_body(), headers=tenant_b())
    assert other.status_code == 404 and other.json()["error"]["code"] == "not_found"
    seed_user(base_ctx.repos, "tenant-b", "ana", documents=2)
    mine = client.post(EXPORT, json=_user_body(), headers=ADMIN).json()
    assert len(mine["sections"]["documents"]) == 1


# ----------------------------------------------------------------------------- erasure
@pytest.mark.offline
def test_erase_a_user_returns_the_receipt(client, base_ctx):
    seed_user(base_ctx.repos, "default", "ana@example.org", events=2)
    res = client.post(ERASURE, json=_user_body("ana@example.org"), headers=ADMIN)
    assert res.status_code == 200
    body = res.json()
    assert body["alias"] == subject_alias(KEY, "default", SubjectKind.USER, "ana@example.org")
    assert body["counts"]["retained_review_events"] == 2 and body["retained"] == list(RETAINED)
    assert "immutabile" in body["notice"] and "ana@example.org" not in res.text
    assert _count("erasure_ledger") == 1 and _count("conversations") == 0


@pytest.mark.offline
def test_erase_a_recipient(client, base_ctx):
    seed_recipient(base_ctx.repos, "default", sent=1, pending=1)
    res = client.post(ERASURE, json=_user_body("mario@example.org", "recipient", channel="email"), headers=ADMIN)
    assert res.status_code == 200 and res.json()["counts"]["outbox_dropped"] == 1
    assert "mario@example.org" not in res.text and base_ctx.repos.recipients.list_active(tenant_id="default") == []


@pytest.mark.offline
def test_the_audit_endpoint_shows_an_erased_reviewer_as_the_alias(client, base_ctx):
    ids = seed_user(base_ctx.repos, "default", "ana@example.org")
    client.post(ERASURE, json=_user_body("ana@example.org"), headers=ADMIN)
    events = client.get(f"/v1/documents/{ids['documents'][0]}/audit-events", headers=ADMIN).json()
    assert {e["reviewer_id"] for e in events} == {subject_alias(KEY, "default", SubjectKind.USER, "ana@example.org")}


@pytest.mark.offline
def test_erasing_another_tenants_subject_is_404_and_changes_nothing(client, base_ctx):
    seed_user(base_ctx.repos, "default", "ana")
    before = (_count("conversations"), _count("messages"), _count("erasure_ledger"))
    res = client.post(ERASURE, json=_user_body(), headers=tenant_b())
    assert res.status_code == 404
    assert (_count("conversations"), _count("messages"), _count("erasure_ledger")) == before


@pytest.mark.offline
def test_a_running_job_blocks_the_erasure_with_409(client, base_ctx):
    seed_user(base_ctx.repos, "default", "ana", jobs=0)
    base_ctx.repos.jobs.create("kind", "ana", {}, tenant_id="default")
    res = client.post(ERASURE, json=_user_body(), headers=ADMIN)
    assert res.status_code == 409 and res.json()["error"]["code"] == "erasure_blocked"
    assert _count("conversations") == 1 and _count("erasure_ledger") == 0


@pytest.mark.offline
@pytest.mark.parametrize("value", [None, "short"])
def test_a_missing_or_short_key_is_503_and_never_echoed(client, base_ctx, monkeypatch, value):
    seed_user(base_ctx.repos, "default", "ana")
    monkeypatch.delenv("ERASURE_KEY") if value is None else monkeypatch.setenv("ERASURE_KEY", value)
    res = client.post(ERASURE, json=_user_body(), headers=ADMIN)
    assert res.status_code == 503 and res.json()["error"]["code"] == "erasure_not_configured"
    assert "short" not in res.text and _count("conversations") == 1 and _count("erasure_ledger") == 0


# ----------------------------------------------------------------------------- the request is never guessed
@pytest.mark.offline
@pytest.mark.parametrize("path,body", [
    (ERASURE, {"kind": "text", "subject": "Mario Rossi"}),                         # never erased by match
    (ERASURE, {"kind": "user", "subject": "ana", "extra": 1}),
    (ERASURE, {"kind": "user", "subject": "  "}),
    (ERASURE, {"kind": "recipient", "subject": "a@b.it"}),                           # a recipient needs its channel
    (ERASURE, {"kind": "user", "subject": "ana", "channel": "email"}),               # and no other kind takes one
    (ERASURE, {"kind": "recipient", "subject": "a@b.it", "channel": "fax"}),
    (EXPORT, {"kind": "text", "subject": "Mario Rossi"}),                            # a text needs its documents
    (EXPORT, {"kind": "text", "subject": "ab", "document_ids": ["x"]}),
    (EXPORT, {"kind": "user", "subject": "ana", "document_ids": ["x"]}),
    (EXPORT, {"kind": "company", "subject": "x"}),
    (EXPORT, {"kind": "user", "subject": 7}),
])
def test_a_request_that_would_have_to_be_guessed_is_422(client, base_ctx, path, body):
    seed_user(base_ctx.repos, "default", "ana")
    before = (_count("conversations"), _count("erasure_ledger"))
    res = client.post(path, json=body, headers=ADMIN)
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"
    assert (_count("conversations"), _count("erasure_ledger")) == before


@pytest.mark.offline
def test_the_text_search_scope_is_explicit(client, upload):
    upload("a.pdf", "Mario Rossi")
    res = client.post(EXPORT, json=_user_body("Mario Rossi", "text", document_ids=[]), headers=ADMIN)
    assert res.status_code == 200 and res.json()["candidates"] == []              # empty means nothing, never everything


# ----------------------------------------------------------------------------- permissions
@pytest.mark.offline
@pytest.mark.parametrize("role", [Role.RSGA, Role.AUDITOR, Role.VIEWER], ids=lambda r: r.value)
@pytest.mark.parametrize("path", [EXPORT, ERASURE])
def test_only_an_admin_may_use_the_privacy_routes(jwt_mode, client, base_ctx, role, path):
    seed_user(base_ctx.repos, "default", "ana")
    res = client.post(path, json=_user_body(), headers=bearer(role=role.value))
    assert res.status_code == 403 and res.json()["error"]["code"] == "access_denied"
    assert _count("conversations") == 1 and _count("erasure_ledger") == 0


@pytest.mark.offline
def test_an_admin_token_is_accepted_and_is_the_requester_of_the_ledger_entry(jwt_mode, client, base_ctx):
    seed_user(base_ctx.repos, "default", "ana")
    res = client.post(ERASURE, json=_user_body(), headers=bearer(role="admin", sub="dpo"))
    assert res.status_code == 200
    with connection() as conn:
        assert [r[0] for r in conn.execute("SELECT requested_by FROM erasure_ledger")] == ["dpo"]


@pytest.mark.offline
def test_privacy_calls_are_rate_limited_like_every_other_route(client, base_ctx, monkeypatch):
    from api.main import create_app
    from fastapi.testclient import TestClient

    monkeypatch.setenv("API_RATE_LIMIT_PER_CALLER_PER_MINUTE", "1")
    limited = TestClient(create_app(lambda: base_ctx), raise_server_exceptions=False)
    seed_user(base_ctx.repos, "default", "ana")
    statuses = [limited.post(EXPORT, json=_user_body(), headers=ADMIN).status_code for _ in range(2)]
    assert statuses == [200, 429]


@pytest.mark.offline
def test_the_search_minimum_equals_the_service_minimum():
    from api.schemas import MIN_SEARCH_CHARS
    from app.services.privacy import MIN_SEARCH_CHARS as SERVICE_MINIMUM

    assert MIN_SEARCH_CHARS == SERVICE_MINIMUM
