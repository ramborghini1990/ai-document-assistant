"""The web UI, driven in a real browser: sign in at the identity provider, upload, run the analysis, ask a question.
Not part of the offline gate. It needs Playwright, which is NOT a dependency of this repository (decision pending):

    pip install playwright                      # then either `playwright install chromium` or set E2E_BROWSER to a Chrome/Edge .exe
    python -m pytest tests/e2e/test_ui_sign_in.py -m e2e -p no:cacheprovider -s

Settings: E2E_UI_URL (default http://localhost:8501), E2E_API_URL (cleanup, default http://127.0.0.1:8000), E2E_BROWSER
(path of a Chromium-based browser), E2E_PILOT_FILE (as in test_pilot_smoke.py; the Keycloak trial file is the default).
A self-signed provider certificate is accepted by the browser (the trial's own); do not point this at a production
provider with it.
"""
from __future__ import annotations

import io
import json
import os
import uuid
from pathlib import Path
from typing import Any, Dict, Iterator

import httpx
import pytest

pytestmark = pytest.mark.e2e

ROOT = Path(__file__).resolve().parents[2]
PILOT_FILE = Path(os.getenv("E2E_PILOT_FILE") or ROOT / "deploy" / "keycloak" / "generated" / "pilot.json")
UI = os.getenv("E2E_UI_URL", "http://localhost:8501").rstrip("/")
API = os.getenv("E2E_API_URL", "http://127.0.0.1:8000").rstrip("/")
POD = "IT001E05324903"
USER = "pilot-admin"


def _invoice_docx() -> bytes:
    from docx import Document

    doc = Document()
    for line in ("Fattura energia elettrica", "Fornitore: eVISO S.p.A.", f"Codice POD: {POD}",
                 "Periodo fatturato: Settembre 2026", "Consumo attivo totale: 12450 kWh",
                 "Importo totale da pagare: 3112,50 EUR", "Data scadenza pagamento: 15/01/2027"):
        doc.add_paragraph(line)
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


@pytest.fixture(scope="module")
def pilot() -> Dict[str, Any]:
    assert PILOT_FILE.exists(), f"{PILOT_FILE} is missing: run deploy/keycloak/setup.py (docs/pilot-setup.md)"
    return dict(json.loads(PILOT_FILE.read_text(encoding="utf-8")))


@pytest.fixture()
def uploaded_name(tmp_path: Path, pilot: Dict[str, Any]) -> Iterator[Path]:
    """The file to upload; the document it creates is removed through the API afterwards."""
    path = tmp_path / f"e2e-ui-fattura-{uuid.uuid4().hex[:8]}.docx"
    path.write_bytes(_invoice_docx())
    yield path
    token_url = f"{pilot['keycloak_url']}/realms/{pilot['realm']}/protocol/openid-connect/token"
    token = httpx.post(token_url, verify=pilot["ca_file"], data={
        "grant_type": "password", "client_id": pilot["smoke_client_id"], "username": USER,
        "password": pilot["users"][USER]["password"]}).json()["access_token"]
    with httpx.Client(base_url=API, headers={"Authorization": f"Bearer {token}"}, timeout=60) as api:
        for document in api.get("/v1/documents").json():
            if document["name"] == path.name:
                api.delete(f"/v1/documents/{document['document_id']}")


def test_sign_in_upload_analyse_and_ask(pilot: Dict[str, Any], uploaded_name: Path) -> None:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        pytest.fail("Playwright is not installed: pip install playwright (see the top of this file)")

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.getenv("E2E_BROWSER") or None)
        page = browser.new_context(ignore_https_errors=True, viewport={"width": 1400, "height": 1000}).new_page()

        # 1. nothing but the sign-in page without a token
        page.goto(UI, timeout=60_000)
        page.get_by_text("Accesso alla piattaforma").wait_for(timeout=60_000)
        assert page.get_by_text("Area Documentale").count() == 0

        # 2. the redirect to the provider and back
        page.get_by_role("button", name="Accedi con il provider aziendale").click()
        page.wait_for_url(f"{pilot['keycloak_url']}/**", timeout=30_000)
        page.fill("#username", USER)
        page.fill("#password", pilot["users"][USER]["password"])
        page.click("#kc-login")
        page.wait_for_url(f"{UI}/**", timeout=30_000)
        page.get_by_text("Aggiungi documenti").wait_for(timeout=60_000)
        assert "Amministratore" in page.inner_text("body")

        # 3. upload, analysis, question
        page.set_input_files("input[type=file]", str(uploaded_name))
        page.get_by_text("Indicizzazione completata").wait_for(timeout=120_000)
        page.get_by_role("button", name="Esegui analisi completa").click()
        page.get_by_text("Pipeline completata con successo").wait_for(timeout=240_000)
        page.get_by_text("Chat Documentale").first.click()
        question = page.locator("textarea").last
        question.fill("Qual è il codice POD della fornitura? Indica il nome del documento e la pagina.")
        question.press("Enter")
        page.get_by_text(POD).last.wait_for(timeout=120_000)
        answer = page.inner_text("body")
        assert uploaded_name.name in answer, "the answer does not name the document"

        # 4. sign out returns to the sign-in page
        page.get_by_role("button", name="Esci").first.click()
        page.get_by_text("Accesso alla piattaforma").wait_for(timeout=60_000)
        browser.close()
