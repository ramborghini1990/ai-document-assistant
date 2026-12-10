"""End-to-end smoke test of a RUNNING stack, the way a pilot user meets it. Not part of the offline gate.

    python -m pytest tests/e2e -m e2e -p no:cacheprovider -s        (see docs/pilot-setup.md, "Smoke test")

What it does, in order, against the real API, the real identity provider, the real worker and the real model:
sign in (token from the provider) -> upload a document -> wait for the ingestion job -> extraction job ->
check the extracted value -> ask a question -> check the answer carries the document's fact and names the document or
a page -> another company's user cannot see it -> delete it (the data-deletion path).

It leaves no document behind. It costs a few model calls and needs GEMINI_API_KEY in the stack.

Settings (environment): E2E_API_URL (default http://127.0.0.1:8000) and ONE way to sign in:
  * E2E_PILOT_FILE: the JSON that deploy/keycloak/setup.py wrote (used by default when that file exists), or
  * E2E_TOKEN_URL + E2E_CLIENT_ID + E2E_USERNAME + E2E_PASSWORD (+ E2E_CA_FILE for a private CA): password grant of a
    test user of your provider, with E2E_OTHER_USERNAME / E2E_OTHER_PASSWORD for a user of a different tenant (required), or
  * E2E_ACCESS_TOKEN: a ready access token (then the isolation step fails: it needs a second tenant's user).
"""
from __future__ import annotations

import io
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator, Optional

import httpx
import pytest

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PILOT_FILE = ROOT / "deploy" / "keycloak" / "generated" / "pilot.json"
API = os.getenv("E2E_API_URL", "http://127.0.0.1:8000").rstrip("/")
POD = "IT001E05324903"
JOB_TIMEOUT_SECONDS = 300


class Provider:
    """How to get an access token for a test user."""

    def __init__(self, token_url: str, client_id: str, verify: Any, users: Dict[str, Dict[str, str]]) -> None:
        self.token_url, self.client_id, self.verify, self.users = token_url, client_id, verify, users

    def token(self, user: str) -> str:
        reply = httpx.post(self.token_url, verify=self.verify, timeout=30, data={
            "grant_type": "password", "client_id": self.client_id,
            "username": user, "password": self.users[user]["password"]})
        assert reply.status_code == 200, f"the provider refused the sign-in of {user}: HTTP {reply.status_code}"
        return str(reply.json()["access_token"])


def _provider() -> Optional[Provider]:
    pilot_file = Path(os.getenv("E2E_PILOT_FILE") or DEFAULT_PILOT_FILE)
    if pilot_file.exists():
        cfg = json.loads(pilot_file.read_text(encoding="utf-8"))
        url = os.getenv("E2E_TOKEN_URL") or (
            f"{cfg['keycloak_url']}/realms/{cfg['realm']}/protocol/openid-connect/token")
        return Provider(url, cfg["smoke_client_id"], cfg["ca_file"], cfg["users"])
    if os.getenv("E2E_TOKEN_URL"):
        users = {os.environ["E2E_USERNAME"]: {"password": os.environ["E2E_PASSWORD"]}}
        if os.getenv("E2E_OTHER_USERNAME"):
            users[os.environ["E2E_OTHER_USERNAME"]] = {"password": os.environ["E2E_OTHER_PASSWORD"]}
        return Provider(os.environ["E2E_TOKEN_URL"], os.environ["E2E_CLIENT_ID"],
                        os.getenv("E2E_CA_FILE") or True, users)
    return None


@pytest.fixture(scope="module")
def provider() -> Optional[Provider]:
    return _provider()


@pytest.fixture(scope="module")
def admin_token(provider: Optional[Provider]) -> str:
    if provider is not None:
        user = os.getenv("E2E_USERNAME") or "pilot-admin"
        return provider.token(user)
    token = os.getenv("E2E_ACCESS_TOKEN")
    if not token:
        pytest.fail("no way to sign in: see the settings at the top of tests/e2e/test_pilot_smoke.py")
    return token


@pytest.fixture(scope="module")
def client(admin_token: str) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=API, headers={"Authorization": f"Bearer {admin_token}"}, timeout=60) as session:
        yield session


@pytest.fixture(scope="module")
def state() -> Dict[str, Any]:
    """What one step hands to the next."""
    return {"filename": f"e2e-fattura-{uuid.uuid4().hex[:8]}.docx"}


def _invoice_docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_heading("Fattura energia elettrica", level=1)
    for line in (
        "Fornitore: eVISO S.p.A.",
        f"Codice POD: {POD}",
        "Periodo fatturato: Settembre 2026",
        "Consumo attivo totale: 12450 kWh",
        "Importo totale da pagare: 3112,50 EUR",
        "Data scadenza pagamento: 15/01/2027",
        "Cliente: Acme Ambiente S.r.l., Via Roma 1, 20100 Milano",
    ):
        doc.add_paragraph(line)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def _wait_for_job(client: httpx.Client, job_id: str) -> Dict[str, Any]:
    deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
    while True:
        reply = client.get(f"/v1/jobs/{job_id}")
        assert reply.status_code == 200, reply.text
        job: Dict[str, Any] = reply.json()
        if job["status"] in ("succeeded", "failed"):
            return job
        assert time.monotonic() < deadline, f"job {job_id} still {job['status']} after {JOB_TIMEOUT_SECONDS}s"
        time.sleep(2)


def test_01_the_api_refuses_a_caller_without_a_token() -> None:
    assert httpx.get(f"{API}/health/ready", timeout=20).status_code == 200
    assert httpx.get(f"{API}/v1/documents", timeout=20).status_code == 401


def test_02_sign_in_with_the_identity_provider(client: httpx.Client) -> None:
    reply = client.get("/v1/documents")
    assert reply.status_code == 200, reply.text
    assert isinstance(reply.json(), list)


def test_03_upload_and_wait_for_ingestion(client: httpx.Client, state: Dict[str, Any]) -> None:
    sent = client.post("/v1/jobs/ingestion", files={"file": (state["filename"], _invoice_docx(),
                       "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    assert sent.status_code == 202, sent.text
    job = _wait_for_job(client, sent.json()["job_id"])
    assert job["status"] == "succeeded", job.get("error")
    assert job["ingestion"]["chunks"] >= 1
    state["document_id"] = job["ingestion"]["document_id"]
    listed = {d["document_id"]: d["name"] for d in client.get("/v1/documents").json()}
    assert listed.get(state["document_id"]) == state["filename"]


def test_04_extraction_finds_the_value(client: httpx.Client, state: Dict[str, Any]) -> None:
    route = {"module_id": "energy_utility", "schema_name": "energy_bill"}
    sent = client.post("/v1/jobs/extraction/manual", json={"document_ids": [state["document_id"]], **route})
    assert sent.status_code == 202, sent.text
    job = _wait_for_job(client, sent.json()["job_id"])
    assert job["status"] == "succeeded", job.get("error")
    assert job["extraction"]["errors"] == {}
    assert job["extraction"]["total_records"] >= 1
    grid = client.post("/v1/review/grid", json={"document_ids": [state["document_id"]], **route})
    assert grid.status_code == 200, grid.text
    cells = " ".join(str(value) for row in grid.json()["rows"] for value in row.values())
    assert POD in cells, "the POD code is not in the extracted records"


def test_05_the_answer_cites_the_document(client: httpx.Client, state: Dict[str, Any]) -> None:
    conversation = client.post("/v1/chat/conversations")
    assert conversation.status_code == 201, conversation.text
    question = ("Qual è il codice POD della fornitura? Indica anche il nome del documento da cui lo hai preso "
                "e la pagina.")
    reply = client.post("/v1/chat/ask", timeout=180, json={
        "document_ids": [state["document_id"]], "conversation_id": conversation.json()["conversation_id"],
        "question": question})
    assert reply.status_code == 200, reply.text
    answer: str = reply.json()["answer"]
    print(f"\n  question: {question}\n  answer:   {answer}")
    assert POD in answer, "the answer does not contain the fact that only the document holds"
    cited = state["filename"] in answer or state["filename"].rsplit(".", 1)[0] in answer
    paged = "pag" in answer.lower()
    assert cited or paged, "the answer names neither the document nor a page"
    print(f"  cites the document by name: {cited}; refers to a page: {paged}")


def test_06_another_company_cannot_see_it(provider: Optional[Provider], state: Dict[str, Any]) -> None:
    """Tenant isolation is a pilot requirement, so a second tenant's user is required (the Keycloak trial has one)."""
    assert provider is not None, "tenant isolation needs a provider with a test user of a second company"
    other = next((name for name, info in provider.users.items() if info.get("tenant") not in (None, "pilot")),
                 os.getenv("E2E_OTHER_USERNAME"))
    assert other, "set E2E_OTHER_USERNAME / E2E_OTHER_PASSWORD: a user of a different tenant"
    with httpx.Client(base_url=API, headers={"Authorization": f"Bearer {provider.token(other)}"}, timeout=60) as session:
        assert state["document_id"] not in {d["document_id"] for d in session.get("/v1/documents").json()}
        assert session.get(f"/v1/documents/{state['document_id']}").status_code == 404


def test_07_delete_the_document(client: httpx.Client, state: Dict[str, Any]) -> None:
    assert client.delete(f"/v1/documents/{state['document_id']}").status_code == 204
    assert client.get(f"/v1/documents/{state['document_id']}").status_code == 404
    assert state["document_id"] not in {d["document_id"] for d in client.get("/v1/documents").json()}
