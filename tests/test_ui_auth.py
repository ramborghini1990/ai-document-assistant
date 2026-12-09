"""The sign-in gate of the web UI (ADR 0013). What each role may do is in `tests/services/test_service_ui_roles.py`."""
import pytest
import streamlit as st

from app.ui import sign_in
from auth_support import token
from ui_support import buttons, click, open_app, pages, run, screen, signed_in, use_jwt


@pytest.fixture(autouse=True)
def jwt_ui(monkeypatch, tmp_path):
    use_jwt(monkeypatch, tmp_path)
    yield monkeypatch
    st.cache_resource.clear()


@pytest.fixture
def database_calls(monkeypatch):
    calls = []
    monkeypatch.setattr("app.services.bootstrap.ensure_schema", lambda: calls.append("ensure_schema"))
    return calls


def _assert_signed_out(at):
    assert not at.sidebar.radio and "Accedi" in buttons(at)
    assert "document_ids" not in at.session_state


@pytest.mark.offline
def test_jwt_mode_without_a_token_renders_only_the_sign_in(database_calls):
    at = open_app()
    _assert_signed_out(at)
    assert database_calls == [] and not at.file_uploader


@pytest.mark.offline
def test_the_sign_in_form_opens_the_workspace():
    at = open_app()
    at.text_input(key="signin_token").input("  " + token(role="rsga") + "  ")
    click(at, "Accedi")
    assert at.sidebar.radio and "Esci" in buttons(at)
    assert at.session_state["user_id"] == "ana"
    assert "Responsabile SGA" in screen(at)


@pytest.mark.offline
def test_a_bad_auth_configuration_stops_before_the_database_is_touched(jwt_ui, database_calls):
    jwt_ui.delenv("AUTH_ISSUER")
    at = open_app()
    assert not at.sidebar.radio and database_calls == []
    assert any("AUTH_" in str(e.value) for e in at.error)


@pytest.mark.offline
def test_header_mode_with_database_url_is_refused(jwt_ui, database_calls):
    jwt_ui.setenv("AUTH_MODE", "headers")
    jwt_ui.setenv("DATABASE_URL", "postgresql://app@db.invalid/app")
    at = open_app()
    assert not at.sidebar.radio and database_calls == [] and at.error


@pytest.mark.offline
def test_header_mode_says_it_is_unauthenticated_and_acts_as_admin(jwt_ui):
    jwt_ui.setenv("AUTH_MODE", "headers")
    at = open_app()
    assert "nessuna autenticazione" in screen(at)
    assert {"Ricarica schemi", "Reset indice vettoriale"} <= buttons(at) and "Esci" not in buttons(at)


@pytest.mark.offline
def test_an_expired_token_signs_the_session_out():
    at = signed_in("admin")
    assert at.sidebar.radio
    at.session_state[sign_in.TOKEN_KEY] = token(exp=1)               # the same session, after the token ran out
    run(at)
    assert not at.sidebar.radio and "Accedi" in buttons(at)
    assert sign_in.TOKEN_KEY not in at.session_state
    assert any("scaduto" in str(e.value) for e in at.error)


@pytest.mark.offline
@pytest.mark.parametrize("changes", [{"tenant_id": ...}, {"role": ...}, {"role": "guest"}, {"sub": "bad id"},
                                     {"aud": "someone-else"}])
def test_a_token_without_a_usable_identity_is_refused_and_nothing_is_defaulted(changes, database_calls):
    at = open_app(token(**changes))
    _assert_signed_out(at)
    assert database_calls == [] and at.error


@pytest.mark.offline
def test_unavailable_keys_do_not_let_the_user_in(jwt_ui, database_calls):
    jwt_ui.delenv("AUTH_PUBLIC_KEY_FILE")
    jwt_ui.setenv("AUTH_JWKS_URL", "http://127.0.0.1:1/certs")       # nothing listens on port 1
    at = open_app(token(kid="k1"))
    _assert_signed_out(at)
    assert database_calls == []
    assert any("non disponibile" in str(e.value) for e in at.error)


@pytest.mark.offline
def test_neither_the_token_nor_a_refused_claim_value_reaches_the_screen_or_the_logs(caplog):
    caplog.set_level("DEBUG")
    refused = token(role="private-role", sub="private-subject")
    at = open_app(refused)
    for text in (screen(at), caplog.text):
        assert refused not in text and "private" not in text
    accepted = token(role="admin")
    at = open_app(accepted)
    assert accepted not in screen(at) and accepted not in caplog.text


# ----------------------------------------------------------------------------- the identity provider session
@pytest.mark.offline
def test_token_paste_stays_available_beside_the_provider_button(jwt_ui):
    jwt_ui.setattr(sign_in, "oidc_configured", lambda: True)
    at = open_app()
    assert {"Accedi con il provider aziendale", "Accedi"} <= buttons(at)
    assert at.text_input(key="signin_token")


@pytest.mark.offline
def test_the_provider_button_is_absent_without_an_oidc_configuration():
    assert "Accedi con il provider aziendale" not in buttons(open_app())


@pytest.mark.offline
def test_a_provider_session_signs_in_with_its_access_token(jwt_ui):
    jwt_ui.setattr(sign_in, "oidc_configured", lambda: True)
    jwt_ui.setattr(sign_in, "provider_tokens", lambda: (token(role="auditor", sub="from-provider"), None))
    at = open_app()
    assert at.sidebar.radio and at.session_state["user_id"] == "from-provider"


@pytest.mark.offline
def test_a_provider_session_with_an_expired_token_is_not_admitted_and_can_sign_out(jwt_ui):
    jwt_ui.setattr(sign_in, "oidc_configured", lambda: True)
    jwt_ui.setattr(sign_in, "provider_tokens", lambda: (token(exp=1), None))
    at = open_app()
    assert not at.sidebar.radio and "Esci" in buttons(at) and at.error


# ----------------------------------------------------------------------------- one browser session, one identity
WORKSPACE = {"document_ids": ["of-ana"], "platform_report": "report-of-ana", "last_dispatch_errors": ["x"]}


def _with_workspace(first_token):
    at = open_app(first_token)
    at.session_state["last_dispatch_errors"] = WORKSPACE["last_dispatch_errors"]
    at.session_state["routed_to"] = {"of-ana": ("m", "s")}
    return run(at)


@pytest.mark.offline
@pytest.mark.parametrize("second", [{"sub": "bruno"}, {"tenant_id": "acme"}, {"role": "viewer"}])
def test_another_identity_or_role_starts_from_a_clean_session(second):
    at = _with_workspace(token(role="admin"))
    at.session_state[sign_in.TOKEN_KEY] = token(**{"role": "admin", **second})
    run(at)
    assert at.session_state["routed_to"] == {} and at.session_state["last_dispatch_errors"] == []
    assert at.session_state["user_id"] == second.get("sub", "ana")


@pytest.mark.offline
def test_a_renewed_token_of_the_same_identity_keeps_the_session():
    at = _with_workspace(token(role="admin"))
    at.session_state[sign_in.TOKEN_KEY] = token(role="admin", jti="renewed")
    run(at)
    assert at.session_state["routed_to"] == {"of-ana": ("m", "s")}


@pytest.mark.offline
def test_signing_out_clears_the_session():
    at = _with_workspace(token(role="admin"))
    click(at, "Esci")
    assert not at.sidebar.radio and "Accedi" in buttons(at)
    for key in (sign_in.TOKEN_KEY, "document_ids", "routed_to", "user_id", "conversation_id"):
        assert key not in at.session_state
    assert pages(at) == set()
