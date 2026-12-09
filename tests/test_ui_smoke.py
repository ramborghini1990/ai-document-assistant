"""Smoke test of the rewired Streamlit module (ADR 0001, Prep Step 5): every page renders against an empty workspace
on the isolated database, without touching a model or the network."""
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parent.parent / "app" / "ui" / "streamlit_app.py"
PAGES = [
    ":material/folder_open:  Area Documentale & Pipeline",
    ":material/business:  Profilo Anagrafico & Utente",
    ":material/chat:  Chat Documentale",
    ":material/analytics:  Estrazione & Revisione",
    ":material/notifications_active:  Avvisi",
]


@pytest.fixture(autouse=True)
def local_mode(monkeypatch):
    """These flows run as the local single-machine install; signing in is covered by `test_ui_auth.py` (ADR 0013)."""
    monkeypatch.setenv("AUTH_MODE", "headers")
    st.cache_resource.clear()
    yield
    st.cache_resource.clear()


def _text(at: AppTest) -> str:
    return " ".join(str(e.value) for e in list(at.info) + list(at.warning) + list(at.markdown) + list(at.metric))


@pytest.mark.offline
@pytest.mark.parametrize("page", PAGES)
def test_every_page_renders_with_an_empty_workspace(page):
    at = AppTest.from_file(str(APP), default_timeout=60)
    at.run()
    assert not at.exception
    if page != PAGES[0]:
        at.sidebar.radio(key="workspace_page").set_value(page).run()
    assert not at.exception, [e.value for e in at.exception]


@pytest.mark.offline
def test_the_session_keeps_only_ids_and_ui_choices():
    at = AppTest.from_file(str(APP), default_timeout=60)
    at.run()
    keys = set(at.session_state)
    assert {"user_id", "conversation_id", "document_ids"} <= keys
    assert not keys & {"extracted_data", "reviewed_data", "indexed_documents", "company_profile", "routing_plan"}
    assert at.session_state["document_ids"] == []


@pytest.mark.offline
def test_the_company_profile_saved_earlier_is_loaded_at_start():
    from app.storage.factory import build_sqlite_repositories

    build_sqlite_repositories().profiles.save("Azienda Persistita S.r.l.")
    at = AppTest.from_file(str(APP), default_timeout=60)
    at.run()
    assert "Azienda Persistita S.r.l." in " ".join(str(m.value) for m in at.sidebar.markdown)
