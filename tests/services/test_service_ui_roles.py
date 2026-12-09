"""What each role sees and can do in the web UI (ADR 0013), on fake model ports and the isolated database. The matrix
itself is `app/domain/auth.py`."""
import dataclasses
import sqlite3

import pytest
import streamlit as st

from app.services import alerts
from app.services.deadlines import sync_deadlines
from app.services.extraction import run_manual_extraction
from app.services.review import review_rows, save_review_rows
from app.ui import sign_in
from auth_support import token
from svc_support import MODULE, SCHEMA
from ui_support import ALERTS, CHAT, EXTRACT, HUB, PROFILE, buttons, click, go, pages, run, screen, signed_in, use_jwt

ROLES = ("admin", "rsga", "auditor", "viewer")
WRITERS = ("admin", "rsga")

RELOAD, NEW_CHAT, RESET = "Ricarica schemi", "Nuova conversazione", "Reset indice vettoriale"
DELETE, EMPTY, ANALYSE = "Elimina documento", "Svuota tutto", "Esegui analisi completa"
REBUILD, BUILD, SAVE_PROFILE = "Rigenera solo fascicolo", "Genera fascicolo", "Salva profilo aziendale"
EXTRACT_NOW, SYNC, DRY_RUN = "Avvia estrazione strutturata", "Sincronizza scadenze dai record", "Simula invio (dry-run)"
SEND, CLEAR_REGISTRY, ADD = "Invia avvisi", "Svuota registro scadenze", "Aggiungi destinatario"
REMOVE, CLEAR_RECIPIENTS = "Rimuovi destinatario", "Svuota tutti i destinatari"

#: action -> the roles that have it
EXPECTED = {
    RELOAD: ("admin",), NEW_CHAT: ("admin", "rsga", "auditor"), RESET: WRITERS,
    DELETE: WRITERS, EMPTY: WRITERS, ANALYSE: WRITERS, REBUILD: WRITERS, BUILD: ("auditor", "viewer"),
    SAVE_PROFILE: ("admin",), EXTRACT_NOW: WRITERS,
    SYNC: WRITERS, DRY_RUN: ("admin", "rsga", "auditor"), SEND: WRITERS, CLEAR_REGISTRY: ("admin",),
    ADD: WRITERS, REMOVE: WRITERS, CLEAR_RECIPIENTS: WRITERS,
}


@pytest.fixture(autouse=True)
def jwt_ui(ctx, monkeypatch, tmp_path):
    use_jwt(monkeypatch, tmp_path)
    monkeypatch.setattr("app.services.bootstrap.build_default_context", lambda: ctx)
    yield monkeypatch
    st.cache_resource.clear()


@pytest.fixture
def archive(ctx, upload):
    """One extracted document with a deadline and one recipient, in the default tenant, uploaded by someone else."""
    document = upload("a.pdf", "alfa")
    run_manual_extraction(ctx, [document.document_id], MODULE, SCHEMA)
    sync_deadlines(ctx, [document.document_id])
    alerts.add_recipient(ctx, "email", "referente@example.test")
    return document


def _open(role, document):
    """A writer owns the document in its session workspace; a read-only role finds it in the tenant archive."""
    state = {"document_ids": [document.document_id]} if role in WRITERS else {}
    at = signed_in(role, state=state)
    at.sidebar.selectbox(key="active_module").set_value(MODULE)
    return run(at)


def _everything(path):
    """Every stored row, except the KPI observations the system itself records (ADR 0014)."""
    with sqlite3.connect(path) as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {t: sorted(map(repr, conn.execute(f"SELECT * FROM {t}"))) for t in tables if t != "kpi_snapshots"}


@pytest.mark.offline
@pytest.mark.parametrize("role", ROLES)
def test_each_role_sees_exactly_its_pages_and_actions(role, archive):
    at = _open(role, archive)
    expected_pages = {HUB, PROFILE, EXTRACT, ALERTS} | ({CHAT} if role != "viewer" else set())
    assert pages(at) == expected_pages
    seen = buttons(at)
    assert bool(at.file_uploader) == (role in WRITERS)
    for page in (PROFILE, EXTRACT, ALERTS):
        seen |= buttons(go(at, page))
    assert {action for action in EXPECTED if action in seen} \
        == {action for action, allowed in EXPECTED.items() if role in allowed}


@pytest.mark.offline
def test_a_viewer_visiting_every_page_writes_nothing(archive, isolated_database):
    before = _everything(isolated_database)
    at = _open("viewer", archive)
    for page in (PROFILE, EXTRACT, ALERTS, HUB):
        go(at, page)
    assert _everything(isolated_database) == before


@pytest.mark.offline
def test_a_read_only_role_sees_its_tenants_archive_and_no_other(ctx, archive, upload):
    upload("segreto.pdf", "beta", context=dataclasses.replace(ctx, tenant_id="tenant-b"))
    at = signed_in("viewer")
    assert at.session_state["document_ids"] == [archive.document_id]
    other = signed_in("viewer", tenant="tenant-c")
    assert other.session_state["document_ids"] == []


@pytest.mark.offline
def test_a_writer_does_not_get_the_archive_as_its_workspace(archive):
    """Otherwise "Svuota tutto" would delete every document of the tenant."""
    assert signed_in("admin").session_state["document_ids"] == []


@pytest.mark.offline
def test_a_downgraded_then_restored_role_never_inherits_the_archive(archive):
    at = signed_in("viewer")
    assert at.session_state["document_ids"] == [archive.document_id]
    at.session_state[sign_in.TOKEN_KEY] = token(role="admin")
    run(at)
    assert at.session_state["document_ids"] == []


@pytest.mark.offline
def test_a_read_only_role_gets_the_report_without_syncing_deadlines(ctx, archive):
    ctx.repos.deadlines.deactivate_all()
    at = _open("viewer", archive)
    click(at, BUILD)
    assert at.session_state["platform_report"].xlsx[:2] == b"PK"
    assert ctx.repos.deadlines.list_active() == []


@pytest.mark.offline
def test_a_read_only_role_survives_two_documents_with_the_same_name(archive, upload):
    upload("a.pdf", "gamma")
    at = _open("auditor", archive)
    click(at, BUILD)
    assert at.session_state["platform_report"] is not None
    go(at, EXTRACT)


@pytest.mark.offline
def test_the_review_grid_is_read_only_without_review_write(ctx, archive):
    at = _open("auditor", archive)
    go(at, EXTRACT)
    assert "sola lettura" in screen(at)
    assert at.dataframe and "_rid" not in at.dataframe[0].value.columns
    assert ctx.repos.reviews.list_events(archive.document_id) == []


@pytest.mark.offline
def test_the_company_profile_is_read_only_without_profile_write(archive):
    at = _open("rsga", archive)
    go(at, PROFILE)
    assert at.text_input(key="tenant_company_name").disabled and at.text_area(key="tenant_address").disabled


@pytest.mark.offline
def test_the_reset_callback_with_an_expired_token_removes_nothing(ctx, archive):
    at = _open("admin", archive)
    at.checkbox(key="confirm_reset_index").check()
    run(at)
    at.session_state[sign_in.TOKEN_KEY] = token(exp=1)
    at.button(key="btn_reset_index").click()
    run(at)
    assert ctx.repos.documents.get(archive.document_id) is not None


@pytest.mark.offline
def test_a_ui_replacement_of_a_reviewed_value_is_audited_with_the_token_subject(ctx, archive):
    rows = review_rows(ctx, [archive.document_id], MODULE, SCHEMA)
    rows[0]["corso_descrizione"] = "Antincendio"
    save_review_rows(ctx, [archive.document_id], MODULE, SCHEMA, rows)
    at = _open("rsga", archive)
    go(at, EXTRACT)
    at.selectbox(key=f"schema_select_{MODULE}").set_value(SCHEMA)
    run(at)
    click(at, EXTRACT_NOW)
    reviewers = [e.reviewer_id for e in ctx.repos.reviews.list_events(archive.document_id)]
    assert reviewers[-1] == "ana"


@pytest.mark.offline
def test_ui_writes_and_the_conversation_belong_to_the_token_tenant_and_subject(ctx):
    at = signed_in("rsga", tenant="acme", sub="carla")
    assert ctx.repos.conversations.get(at.session_state["conversation_id"], tenant_id="acme").user_id == "carla"
    go(at, ALERTS)
    at.text_input(key="new_alert_addr").input("carla@acme.test")
    click(at, ADD)
    assert [r.address for r in ctx.repos.recipients.list_active(tenant_id="acme")] == ["carla@acme.test"]
    assert ctx.repos.recipients.list_active() == []


@pytest.mark.offline
def test_another_tenants_admin_sees_none_of_the_default_tenants_deadlines(archive):
    at = signed_in("admin", tenant="acme")
    go(at, ALERTS)
    assert any(m.label == "Scadenze attive" and str(m.value) == "0" for m in at.metric)
    assert "referente@example.test" not in " ".join(str(d.value) for d in at.dataframe)
