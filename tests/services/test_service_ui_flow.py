"""End-to-end flows of the rewired Streamlit module (AppTest) on fake model ports and the isolated database: the UI
only reads widgets and calls services, so every effect must show up in the repositories."""
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app.services import chat
from svc_support import MODULE, SCHEMA

APP = Path(__file__).resolve().parents[2] / "app" / "ui" / "streamlit_app.py"
HUB, _PROFILE, CHAT, EXTRACT, ALERTS = [
    ":material/folder_open:  Area Documentale & Pipeline",
    ":material/business:  Profilo Anagrafico & Utente",
    ":material/chat:  Chat Documentale",
    ":material/analytics:  Estrazione & Revisione",
    ":material/notifications_active:  Avvisi",
]


@pytest.fixture
def app(ctx, upload, monkeypatch):
    """A running app whose session already owns one uploaded document (ingested through the service)."""
    st.cache_resource.clear()                                   # the cached context of earlier runs must not leak in
    monkeypatch.setenv("AUTH_MODE", "headers")                  # the local install; roles: test_service_ui_roles.py
    monkeypatch.setattr("app.services.bootstrap.build_default_context", lambda: ctx)
    doc = upload("a.pdf", "alfa")
    at = AppTest.from_file(str(APP), default_timeout=120)
    at.session_state["user_id"] = ctx.user_id
    at.session_state["conversation_id"] = chat.new_conversation(ctx)
    at.session_state["document_ids"] = [doc.document_id]
    at.doc = doc
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    yield at
    st.cache_resource.clear()


def _go(at, page):
    at.sidebar.radio(key="workspace_page").set_value(page).run()
    assert not at.exception, [e.value for e in at.exception]


def _click(at, label):
    next(b for b in at.button if b.label == label).click().run()
    assert not at.exception, [e.value for e in at.exception]


@pytest.mark.offline
def test_the_pipeline_run_persists_results_and_builds_the_report(app, ctx):
    app.button(key="btn_run_pipeline").click().run()
    assert not app.exception, [e.value for e in app.exception]
    assert any("Fascicolo pronto" in str(s.value) for s in app.success)
    report = app.session_state["platform_report"]
    assert report is not None and report.xlsx[:2] == b"PK" and report.docx[:2] == b"PK"
    assert ctx.repos.extractions.list_schemas(app.doc.document_id)            # the result lives in the repository
    assert app.session_state["routed_to"][app.doc.document_id]


@pytest.mark.offline
def test_manual_extraction_deadline_sync_and_removal_flow(app, ctx, fakes):
    _go(app, EXTRACT)
    app.sidebar.selectbox(key="active_module").set_value(MODULE).run()
    app.selectbox(key=f"schema_select_{MODULE}").set_value(SCHEMA).run()
    _click(app, "Avvia estrazione strutturata")
    assert any("Record estratti: 1" in str(s.value) for s in app.success)
    assert ctx.repos.extractions.load_result(app.doc.document_id, SCHEMA) is not None
    assert any(m.label == "Record disponibili per revisione" and str(m.value) == "1" for m in app.metric)

    _go(app, ALERTS)
    _click(app, "Sincronizza scadenze dai record")
    assert [d.due_date for d in ctx.repos.deadlines.list_active()] == ["2027-01-31"]
    assert any(m.label == "Scadenze attive" and str(m.value) == "1" for m in app.metric)

    _go(app, HUB)
    app.button(key="btn_delete_doc").click().run()
    assert not app.exception and app.session_state["document_ids"] == []
    assert ctx.repos.deadlines.list_active() == [] and fakes.index.chunks == []
    assert ctx.repos.documents.get(app.doc.document_id) is None


@pytest.mark.offline
def test_chat_answers_from_the_workspace_documents(app, ctx, fakes):
    _go(app, CHAT)
    app.chat_input[0].set_value("Di cosa parla il documento?").run()
    assert not app.exception, [e.value for e in app.exception]
    assert len(fakes.answers.prompts) == 1 and "alfa" in fakes.answers.prompts[0]
    assert [m["role"] for m in chat.history(ctx, app.session_state["conversation_id"])] == ["user", "assistant"]


@pytest.mark.offline
def test_the_review_grid_is_saved_to_the_repository_on_a_rerun(app, ctx):
    _go(app, EXTRACT)
    app.sidebar.selectbox(key="active_module").set_value(MODULE).run()
    app.selectbox(key=f"schema_select_{MODULE}").set_value(SCHEMA).run()
    _click(app, "Avvia estrazione strutturata")
    assert ctx.repos.reviews.list_events(app.doc.document_id) == []           # an unchanged grid writes no audit event
    app.run()
    assert not app.exception and ctx.repos.reviews.list_events(app.doc.document_id) == []


@pytest.mark.offline
def test_two_documents_with_the_same_name_are_reported_not_raised(app, ctx, upload):
    twin = upload("a.pdf", "beta")                               # same display name as the fixture's document
    app.session_state["document_ids"] = [app.doc.document_id, twin.document_id]
    app.run()
    assert not app.exception, [e.value for e in app.exception]
    assert any("stesso nome" in str(e.value) for e in app.error)
    _go(app, EXTRACT)                                            # the review grid does not raise either


@pytest.mark.offline
def test_a_skipped_duplicate_upload_is_shown_until_dismissed(app):
    app.session_state["skipped_uploads"] = {"a.pdf": "Esiste già un documento con lo stesso nome"}
    app.run()
    assert any("a.pdf: Esiste già" in str(w.value) for w in app.warning)
    app.button(key="btn_clear_skipped").click().run()
    assert app.session_state["skipped_uploads"] == {} and not any("Esiste già" in str(w.value) for w in app.warning)
