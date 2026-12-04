"""Chat, alerts and the company profile through HTTP, each scoped to the caller's tenant (ADR 0007)."""
import sqlite3

import pytest

from api_support import REVIEWER, tenant_b


def _conversation(client, headers=REVIEWER):
    res = client.post("/v1/chat/conversations", headers=headers)
    assert res.status_code == 201, res.text
    return res.json()["conversation_id"]


def _ask(client, conversation_id, question, ids, headers=REVIEWER):
    return client.post("/v1/chat/ask", json={"conversation_id": conversation_id, "question": question,
                                             "document_ids": ids}, headers=headers)


def _log_rows():
    from app.config import get_db_path
    with sqlite3.connect(get_db_path()) as conn:
        return conn.execute("SELECT status FROM alert_log").fetchall()


# ----------------------------------------------------------------------------- chat
@pytest.mark.offline
def test_ask_returns_the_answer_and_saves_both_messages(doc, client, fakes):
    a = doc("a.pdf", "il corso scade a marzo")
    conversation = _conversation(client)
    res = _ask(client, conversation, "Quando scade il corso?", [a])
    assert res.status_code == 200 and res.json() == {"answer": "risposta di prova"}
    history = client.get(f"/v1/chat/conversations/{conversation}", headers=REVIEWER).json()
    assert [(m["role"], m["content"]) for m in history] == [("user", "Quando scade il corso?"),
                                                            ("assistant", "risposta di prova")]
    assert "il corso scade a marzo" in fakes.answers.prompts[0]


@pytest.mark.offline
@pytest.mark.parametrize("question", ["", "   "])
def test_blank_question_is_422_and_no_model_call(doc, client, fakes, question):
    a = doc("a.pdf", "testo")
    res = _ask(client, _conversation(client), question, [a])
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"
    assert fakes.answers.prompts == [] and fakes.index.chunks[0]["document_id"] == a


@pytest.mark.offline
def test_empty_document_ids_is_422(client):
    assert _ask(client, _conversation(client), "domanda", []).status_code == 422


@pytest.mark.offline
def test_no_live_documents_is_404_and_saves_nothing(doc, client, fakes):
    foreign = doc("t.pdf", "altro", headers=tenant_b())
    conversation = _conversation(client)
    res = _ask(client, conversation, "domanda", [foreign])
    assert res.status_code == 404 and res.json()["error"]["code"] == "no_documents"
    assert fakes.answers.prompts == []
    assert client.get(f"/v1/chat/conversations/{conversation}", headers=REVIEWER).json() == []


@pytest.mark.offline
def test_answer_failure_is_502_and_saves_neither_message(doc, client, fakes):
    a = doc("a.pdf", "testo")
    conversation = _conversation(client)
    fakes.answers.fail = True
    res = _ask(client, conversation, "domanda", [a])
    assert res.status_code == 502 and res.json()["error"]["code"] == "answer_failed"
    assert client.get(f"/v1/chat/conversations/{conversation}", headers=REVIEWER).json() == []


@pytest.mark.offline
def test_retrieval_failure_is_502(doc, client, fakes):
    a = doc("a.pdf", "testo")
    fakes.index.fail_retrieve = True
    assert _ask(client, _conversation(client), "domanda", [a]).status_code == 502


@pytest.mark.offline
def test_retrieval_is_limited_to_the_tenants_own_documents(doc, client, fakes):
    mine = doc("a.pdf", "contenuto pubblico")
    foreign = doc("t.pdf", "segreto dell'altro tenant", headers=tenant_b())
    res = _ask(client, _conversation(client), "domanda", [mine, foreign])
    assert res.status_code == 200
    assert "contenuto pubblico" in fakes.answers.prompts[0] and "segreto" not in fakes.answers.prompts[0]


@pytest.mark.offline
def test_a_conversation_belongs_to_its_creator(doc, client):
    a = doc("a.pdf", "testo")
    conversation = _conversation(client)
    other = {"X-Reviewer-ID": "rev-2"}
    assert _ask(client, conversation, "domanda", [a], headers=other).status_code == 404
    assert client.get(f"/v1/chat/conversations/{conversation}", headers=other).status_code == 404
    assert _ask(client, "mai-esistita", "domanda", [a]).status_code == 404


@pytest.mark.offline
def test_chat_needs_a_reviewer(client):
    assert client.post("/v1/chat/conversations").status_code == 400
    assert client.post("/v1/chat/conversations", headers={"X-Tenant-ID": "tenant-b"}).status_code == 400
    assert client.get("/v1/chat/conversations/x").status_code == 400


@pytest.mark.offline
def test_another_tenant_chats_about_its_own_documents(doc, client, fakes):
    theirs = doc("t.pdf", "contenuto estraneo", headers=tenant_b())
    mine = doc("a.pdf", "contenuto di casa")
    conversation = _conversation(client, headers=tenant_b())
    res = _ask(client, conversation, "domanda", [theirs, mine], headers=tenant_b())
    assert res.status_code == 200
    assert "contenuto estraneo" in fakes.answers.prompts[0] and "contenuto di casa" not in fakes.answers.prompts[0]


@pytest.mark.offline
def test_same_reviewer_cannot_read_a_conversation_across_tenants(doc, client, fakes):
    a = doc("a.pdf", "testo")
    conversation = _conversation(client)
    assert _ask(client, conversation, "domanda riservata", [a]).status_code == 200
    assert client.get(f"/v1/chat/conversations/{conversation}", headers=tenant_b()).status_code == 404
    assert _ask(client, conversation, "domanda", [a], headers=tenant_b()).status_code == 404
    assert len(fakes.answers.prompts) == 1
    assert len(client.get(f"/v1/chat/conversations/{conversation}", headers=REVIEWER).json()) == 2


# ----------------------------------------------------------------------------- alert recipients
@pytest.mark.offline
@pytest.mark.parametrize("channel,address", [("fax", "123456789"), ("email", "senza-chiocciola"), ("email", "  "),
                                              ("sms", "123")])
def test_invalid_recipient_is_422_and_not_stored(client, channel, address):
    res = client.post("/v1/alerts/recipients", json={"channel": channel, "address": address}, headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "invalid_recipient"
    assert client.get("/v1/alerts/recipients").json() == []


@pytest.mark.offline
def test_recipient_lifecycle(client):
    created = client.post("/v1/alerts/recipients", json={"channel": "email", "address": " ana@example.org "},
                          headers=REVIEWER)
    assert created.status_code == 201
    (item,) = created.json()
    assert (item["channel"], item["address"]) == ("email", "ana@example.org") and "active" not in item
    assert client.delete(f"/v1/alerts/recipients/{item['id']}", headers=REVIEWER).status_code == 204
    assert client.delete(f"/v1/alerts/recipients/{item['id']}", headers=REVIEWER).status_code == 404
    client.post("/v1/alerts/recipients", json={"channel": "sms", "address": "+390123456789"}, headers=REVIEWER)
    assert client.delete("/v1/alerts/recipients", headers=REVIEWER).json() == {"deactivated": 1}


@pytest.mark.offline
def test_recipient_changes_need_a_reviewer(client):
    assert client.post("/v1/alerts/recipients", json={"channel": "email", "address": "a@b.it"}).status_code == 400
    assert client.delete("/v1/alerts/recipients").status_code == 400
    assert client.get("/v1/alerts/recipients").json() == []


@pytest.mark.offline
def test_channel_status_lists_missing_setting_names_never_values(client, monkeypatch):
    for name in ("SMTP_HOST", "TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "TWILIO_FROM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SMTP_PASSWORD", "s3cr3t-value")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "")
    res = client.get("/v1/alerts/channels")
    assert "s3cr3t-value" not in res.text
    by_name = {c["name"]: c for c in res.json()}
    assert by_name["Email"] == {"name": "Email", "configured": False, "missing_settings": ["SMTP_HOST"]}
    assert by_name["SMS"]["configured"] is False and "TWILIO_AUTH_TOKEN" in by_name["SMS"]["missing_settings"]


# ----------------------------------------------------------------------------- dispatch
@pytest.fixture
def due_alert(extracted, client, monkeypatch):
    """Active deadlines on the threshold and one email recipient, with no channel configured."""
    monkeypatch.delenv("SMTP_HOST", raising=False)
    ids, _ = extracted
    client.post("/v1/deadlines/sync", json={"document_ids": ids})
    client.post("/v1/alerts/recipients", json={"channel": "email", "address": "ana@example.org"}, headers=REVIEWER)
    return ids


@pytest.mark.offline
def test_dispatch_defaults_to_dry_run_and_never_logs_sent(due_alert, client):
    res = client.post("/v1/alerts/dispatch")
    body = res.json()
    assert res.status_code == 200 and body["dry_run"] is True and body["errors"] == []
    assert _log_rows() == []


@pytest.mark.offline
def test_blocked_live_dispatch_is_409_with_blockers_and_sends_nothing(due_alert, client):
    ready = client.get("/v1/alerts/readiness").json()
    assert ready["can_send"] is False and ready["email_configured"] is False and ready["n_email"] == 1
    res = client.post("/v1/alerts/dispatch", params={"dry_run": "false"}, headers=REVIEWER)
    assert res.status_code == 409 and res.json()["error"]["code"] == "dispatch_blocked"
    assert res.json()["error"]["details"]["blockers"] == ready["blockers"] and ready["blockers"]
    assert _log_rows() == []


@pytest.mark.offline
def test_live_dispatch_without_reviewer_is_400_before_the_readiness_check(due_alert, client, monkeypatch):
    from app.services import alerts as alerts_service
    monkeypatch.setattr(alerts_service, "send_alerts", lambda ctx: pytest.fail("a live send was attempted"))
    res = client.post("/v1/alerts/dispatch", params={"dry_run": "false"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "missing_reviewer"


@pytest.mark.offline
def test_unconfigured_channel_is_counted_simulated_never_sent(due_alert, client, monkeypatch):
    """Principle 5 through the API: when the readiness check lets a send through on an unconfigured notifier, the
    dispatcher counts it as simulated and logs no `sent` row."""
    from app.alerts.dispatcher import DispatchReadiness
    from app.services import alerts as alerts_service
    permissive = DispatchReadiness(True, (), (), 2, 2, 1, 0, False, False, 2)
    monkeypatch.setattr(alerts_service, "check_dispatch_readiness", lambda today=None, **inputs: permissive)
    res = client.post("/v1/alerts/dispatch", params={"dry_run": "false"}, headers=REVIEWER)
    assert res.status_code == 200 and res.json()["dry_run"] is False
    assert res.json()["stats"]["simulated"] >= 1 and res.json()["stats"]["sent_email"] == 0
    assert "sent" not in [status for (status,) in _log_rows()]


# ----------------------------------------------------------------------------- profile
@pytest.mark.offline
def test_profile_put_get_trims_values(client):
    assert client.get("/v1/profile").json() == {"company_name": "", "vat_number": "", "address": "",
                                                "rsga_name": "", "technical_director": ""}
    res = client.put("/v1/profile", json={"company_name": "  Acme Srl ", "vat_number": " IT123 "}, headers=REVIEWER)
    assert res.status_code == 200 and res.json()["company_name"] == "Acme Srl" and res.json()["vat_number"] == "IT123"
    assert client.get("/v1/profile").json()["company_name"] == "Acme Srl"


@pytest.mark.offline
def test_profile_put_needs_a_reviewer_and_rejects_unknown_keys(client):
    assert client.put("/v1/profile", json={"company_name": "X"}).status_code == 400
    res = client.put("/v1/profile", json={"company_name": "X", "logo": "y"}, headers=REVIEWER)
    assert res.status_code == 422 and res.json()["error"]["code"] == "validation_error"
    assert client.get("/v1/profile").json()["company_name"] == ""


@pytest.mark.offline
def test_profile_is_isolated_per_tenant(client):
    client.put("/v1/profile", json={"company_name": "Azienda di casa"}, headers=REVIEWER)
    assert client.get("/v1/profile", headers=tenant_b()).json()["company_name"] == ""
    assert client.put("/v1/profile", json={"company_name": "Estranea"}, headers=tenant_b()).status_code == 200
    assert client.get("/v1/profile").json()["company_name"] == "Azienda di casa"
    assert client.get("/v1/profile", headers=tenant_b()).json()["company_name"] == "Estranea"


@pytest.mark.offline
@pytest.mark.parametrize("method,path,body", [
    ("get", "/v1/profile", None), ("put", "/v1/profile", {"company_name": "X"}),
    ("post", "/v1/reports/module/iso_14001", {"document_ids": ["x"]}),
    ("post", "/v1/reports/platform", {"document_ids": ["x"], "preferred_module": "iso_14001"}),
    ("post", "/v1/chat/conversations", None), ("get", "/v1/chat/conversations/x", None),
    ("post", "/v1/chat/ask", {"conversation_id": "x", "question": "q", "document_ids": ["x"]}),
    ("get", "/v1/alerts/channels", None), ("get", "/v1/alerts/recipients", None),
    ("post", "/v1/alerts/recipients", {"channel": "email", "address": "a@b.it"}),
    ("delete", "/v1/alerts/recipients", None), ("get", "/v1/alerts/readiness", None),
    ("post", "/v1/alerts/dispatch", None)])
@pytest.mark.parametrize("value", ["", "  ", "bad tenant"])
def test_a_malformed_tenant_header_is_400_on_every_formerly_gated_endpoint(client, method, path, body, value):
    headers = {"X-Tenant-ID": value, **REVIEWER}
    res = getattr(client, method)(path, headers=headers, **({"json": body} if body is not None else {}))
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_tenant_id", res.text
    assert client.get("/v1/profile").json()["company_name"] == ""


@pytest.mark.offline
def test_recipients_are_invisible_and_undeletable_across_tenants(client):
    (ours,) = client.post("/v1/alerts/recipients", json={"channel": "email", "address": "a@b.it"},
                          headers=REVIEWER).json()
    them = {**tenant_b(), **REVIEWER}
    assert client.get("/v1/alerts/recipients", headers=them).json() == []
    assert client.delete(f"/v1/alerts/recipients/{ours['id']}", headers=them).status_code == 404
    assert client.delete("/v1/alerts/recipients", headers=them).json() == {"deactivated": 0}
    assert client.get("/v1/alerts/recipients").json() == [ours]


@pytest.mark.offline
def test_another_tenants_dispatch_never_uses_our_recipients(due_alert, client):
    ready = client.get("/v1/alerts/readiness", headers=tenant_b()).json()
    assert (ready["n_email"], ready["n_deadlines"], ready["can_send"]) == (0, 0, False)
    res = client.post("/v1/alerts/dispatch", headers=tenant_b())
    assert res.status_code == 200 and res.json()["stats"]["sent_email"] == 0


@pytest.mark.offline
def test_the_tenant_scoped_endpoints_stay_open_to_other_tenants(client):
    for path in ("/v1/documents", "/v1/deadlines", "/v1/dashboard/kpis", "/v1/catalog/modules", "/v1/catalog/routes"):
        assert client.get(path, headers=tenant_b()).status_code == 200, path
