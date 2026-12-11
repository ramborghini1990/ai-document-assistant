"""The model quota through HTTP and jobs (ADR 0021): a refusal is a 429 `quota_exceeded` before any model call, and a job
that meets it fails with the same code."""
import json

import pytest

from api_support import MODULE, REVIEWER, SCHEMA, tenant_b

ROUTE = {"module_id": MODULE, "schema_name": SCHEMA}
ENV = ("MODEL_QUOTA_EXTRACTION_MONTHLY", "MODEL_QUOTA_EMBEDDING_MONTHLY", "MODEL_QUOTA_ANSWER_MONTHLY",
       "MODEL_QUOTA_TENANT_OVERRIDES")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


def _conversation(client, headers=REVIEWER):
    res = client.post("/v1/chat/conversations", headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["conversation_id"]


def _ask(client, conversation_id, ids, headers=REVIEWER):
    return client.post("/v1/chat/ask", json={"conversation_id": conversation_id, "question": "Quando scade?",
                                             "document_ids": ids}, headers=headers)


def _assert_refused(res):
    assert res.status_code == 429, res.text
    error = res.json()["error"]
    assert error["code"] == "quota_exceeded" and "Limite mensile" in error["message"] and error["details"] is None
    assert "Retry-After" not in res.headers                  # the allowance comes back next month, not in N seconds


@pytest.mark.offline
def test_a_chat_question_over_the_limit_is_a_429_and_nothing_is_saved(doc, client, fakes, monkeypatch):
    first = doc("a.pdf", "il corso scade a marzo")
    conversation = _conversation(client)
    monkeypatch.setenv("MODEL_QUOTA_ANSWER_MONTHLY", "1")
    assert _ask(client, conversation, [first]).status_code == 200
    _assert_refused(_ask(client, conversation, [first]))
    assert len(fakes.answers.prompts) == 1
    assert len(client.get(f"/v1/chat/conversations/{conversation}", headers=REVIEWER).json()) == 2


@pytest.mark.offline
def test_a_synchronous_extraction_over_the_limit_is_a_429_and_calls_no_model(doc, client, fakes, monkeypatch):
    ids = [doc("a.pdf", "alfa"), doc("b.pdf", "beta")]
    monkeypatch.setenv("MODEL_QUOTA_EXTRACTION_MONTHLY", "1")
    _assert_refused(client.post("/v1/extraction/manual", json={"document_ids": ids, **ROUTE}, headers=REVIEWER))
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_an_upload_over_the_embedding_limit_is_a_429_and_stores_nothing(upload, client, fakes, monkeypatch):
    monkeypatch.setenv("MODEL_QUOTA_EMBEDDING_MONTHLY", "0")
    _assert_refused(upload("a.pdf", "alfa"))
    assert fakes.embedder.calls == 0 and fakes.index.chunks == []


@pytest.mark.offline
def test_a_job_that_meets_the_limit_fails_with_the_same_code(doc, client, job_queue, fakes, monkeypatch):
    ids = [doc("a.pdf", "alfa")]
    monkeypatch.setenv("MODEL_QUOTA_EXTRACTION_MONTHLY", "0")
    job_id = client.post("/v1/jobs/extraction/manual", json={"document_ids": ids, **ROUTE},
                         headers=REVIEWER).json()["job_id"]
    job_queue.run_next()
    body = client.get(f"/v1/jobs/{job_id}", headers=REVIEWER).json()
    assert body["status"] == "failed" and body["error"]["code"] == "quota_exceeded"
    assert "Limite mensile" in body["error"]["message"] and fakes.extractor.calls == []


@pytest.mark.offline
def test_an_ingestion_job_over_the_limit_fails_before_any_embedding(client, job_queue, fakes, monkeypatch):
    monkeypatch.setenv("MODEL_QUOTA_EMBEDDING_MONTHLY", "0")
    job_id = client.post("/v1/jobs/ingestion", files={"file": ("a.txt", b"contenuto", "text/plain")},
                         headers=REVIEWER).json()["job_id"]
    job_queue.run_next()
    body = client.get(f"/v1/jobs/{job_id}", headers=REVIEWER).json()
    assert body["status"] == "failed" and body["error"]["code"] == "quota_exceeded"
    assert fakes.embedder.calls == 0


@pytest.mark.offline
def test_one_tenants_limit_does_not_touch_another(doc, client, fakes, monkeypatch):
    mine = doc("a.pdf", "alfa")
    theirs = doc("b.pdf", "beta", tenant_b())
    monkeypatch.setenv("MODEL_QUOTA_EXTRACTION_MONTHLY", "0")
    monkeypatch.setenv("MODEL_QUOTA_TENANT_OVERRIDES", json.dumps({"tenant-b": {"extraction": None}}))
    _assert_refused(client.post("/v1/extraction/manual", json={"document_ids": [mine], **ROUTE}, headers=REVIEWER))
    res = client.post("/v1/extraction/manual", json={"document_ids": [theirs], **ROUTE}, headers=tenant_b())
    assert res.status_code == 200, res.text


@pytest.mark.offline
def test_a_bad_quota_setting_is_a_500_never_an_unlimited_call(doc, client, fakes, monkeypatch):
    ids = [doc("a.pdf", "alfa")]
    monkeypatch.setenv("MODEL_QUOTA_EXTRACTION_MONTHLY", "many")
    res = client.post("/v1/extraction/manual", json={"document_ids": ids, **ROUTE}, headers=REVIEWER)
    assert res.status_code == 500 and res.json()["error"]["code"] == "internal_error"
    assert "many" not in res.text and fakes.extractor.calls == []
