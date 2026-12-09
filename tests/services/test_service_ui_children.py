"""The review page shows one editor per child set and saves the record grid and the child grids in one call (ADR 0016)."""
from pathlib import Path
from types import SimpleNamespace

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from app.services import chat
from app.services.review import review_child_grid, review_grid, save_review_grid
from child_support import PERMIT_ROUTE, PERMIT_SET, PermitExtractor
from fakes_support import FakeAnswers, FakeEmbedder, FakeIndex, FakeLoader

MODULE, SCHEMA = PERMIT_ROUTE
APP = Path(__file__).resolve().parents[2] / "app" / "ui" / "streamlit_app.py"
EXTRACT = ":material/analytics:  Estrazione & Revisione"


@pytest.fixture
def fakes() -> SimpleNamespace:
    """Overrides the fixture of conftest.py: the model fake returns a permit with two conditions."""
    return SimpleNamespace(loader=FakeLoader(), embedder=FakeEmbedder(), index=FakeIndex(), answers=FakeAnswers(),
                           extractor=PermitExtractor())


@pytest.fixture
def app(ctx, upload, monkeypatch):
    st.cache_resource.clear()
    monkeypatch.setenv("AUTH_MODE", "headers")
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


def _extract(app):
    app.sidebar.radio(key="workspace_page").set_value(EXTRACT).run()
    app.sidebar.selectbox(key="active_module").set_value(MODULE).run()
    app.selectbox(key=f"schema_select_{MODULE}").set_value(SCHEMA).run()
    next(b for b in app.button if b.label == "Avvia estrazione strutturata").click().run()
    assert not app.exception, [e.value for e in app.exception]


@pytest.mark.offline
def test_the_review_page_lists_the_child_set_and_an_unchanged_rerun_writes_nothing(app, ctx):
    _extract(app)
    assert any("Prescrizioni con scadenza" in str(m.value) for m in app.markdown)
    app.run()
    assert not app.exception, [e.value for e in app.exception]
    assert ctx.repos.reviews.list_events(app.doc.document_id) == []
    grid = review_child_grid(ctx, [app.doc.document_id], MODULE, SCHEMA, PERMIT_SET)
    assert grid["testo"].tolist() == ["Installare il misuratore", "Inviare il piano"]


@pytest.mark.offline
def test_the_page_saves_both_grids_in_one_call_exactly_as_the_services_do(app, ctx):
    """What the page submits on a rerun is `save_review_grid(parent, edited_children={set: grid})`."""
    _extract(app)
    ids = [app.doc.document_id]
    parent_df = review_grid(ctx, ids, MODULE, SCHEMA)
    child_df = review_child_grid(ctx, ids, MODULE, SCHEMA, PERMIT_SET)
    child_df.loc[0, "responsabile"] = "Ing. Verdi"
    out = save_review_grid(ctx, ids, MODULE, SCHEMA, parent_df, edited_children={PERMIT_SET: child_df})
    assert (out.changed, out.events) == (True, 1)
    app.run()
    assert not app.exception, [e.value for e in app.exception]
    assert [e.field_name for e in ctx.repos.reviews.list_events(app.doc.document_id)] == [f"{PERMIT_SET}[c1].responsabile"]
