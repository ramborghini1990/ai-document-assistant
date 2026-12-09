"""Sign-in of the web UI (ADR 0013). Presentation only: it reads the form and Streamlit's OIDC session and asks
`app.services.auth` who that is.

The caller is verified again on every run, so a session ends when its token does. One browser session serves one
identity: when the tenant, the user or the roles change, everything the session held is dropped.
"""
from __future__ import annotations

import logging
from typing import NoReturn, Optional, Tuple, Union, cast

import streamlit as st

from app.services.auth import HeaderAuthenticator, Principal, Role, UiAuthenticator, build_ui_authenticator
from app.services.errors import AccessDenied, AuthenticationFailed, AuthUnavailable

logger = logging.getLogger(__name__)

TOKEN_KEY = "_signin_access_token"          # a pasted token, kept in the server's memory for this session only
_PRINCIPAL_KEY = "_signin_principal"
_IDENTITY_KEY = "_signin_identity"
_REFUSED = (AuthenticationFailed, AccessDenied, AuthUnavailable)

ROLE_LABELS = {Role.ADMIN: "Amministratore", Role.RSGA: "Responsabile SGA", Role.AUDITOR: "Auditor",
               Role.VIEWER: "Sola lettura"}


@st.cache_resource
def _authenticator() -> Union[HeaderAuthenticator, UiAuthenticator]:
    return build_ui_authenticator()                      # once per process: one cache of the provider's keys


def oidc_configured() -> bool:
    """Whether `.streamlit/secrets.toml` has an `[auth]` section (Streamlit adds `is_logged_in` only then)."""
    return "is_logged_in" in st.user


def provider_tokens() -> Optional[Tuple[Optional[str], Optional[str]]]:
    """(access token, ID token) of a sign-in at the identity provider; `None` without one. A token is there only when
    `expose_tokens` names it."""
    if not oidc_configured() or not st.user["is_logged_in"]:
        return None
    tokens = st.user.tokens
    return tokens.get("access"), tokens.get("id")


def _verify(authenticator: UiAuthenticator) -> Optional[Principal]:
    """The caller of this run, `None` when nothing was presented. Raises when what was presented is refused."""
    pasted = st.session_state.get(TOKEN_KEY)
    if pasted is not None:
        return authenticator.from_pasted(pasted)
    tokens = provider_tokens()
    return None if tokens is None else authenticator.from_provider(*tokens)


def _identity(principal: Principal) -> Tuple[Optional[str], str, Tuple[str, ...]]:
    return principal.tenant_id, principal.user_id, tuple(sorted(role.value for role in principal.roles))


def _bind_session(principal: Principal) -> None:
    identity = _identity(principal)
    if st.session_state.get(_IDENTITY_KEY, identity) != identity:
        for key in [k for k in st.session_state if k != TOKEN_KEY]:
            del st.session_state[key]
    st.session_state[_IDENTITY_KEY] = identity
    st.session_state[_PRINCIPAL_KEY] = principal


def principal() -> Principal:
    """The caller `require_sign_in` admitted in this run. In header mode the identity is the session's anonymous user.
    There is no default: without a sign-in this raises `KeyError`."""
    authenticator = _authenticator()
    if isinstance(authenticator, HeaderAuthenticator):
        return authenticator.principal(None, st.session_state.get("user_id"))
    return cast(Principal, st.session_state[_PRINCIPAL_KEY])


def verified() -> Optional[Principal]:
    """For widget callbacks, which run before the script and therefore before its sign-in check: the caller verified
    again, only if it is still the one this session belongs to. Renders nothing."""
    try:
        authenticator = _authenticator()
        if isinstance(authenticator, HeaderAuthenticator):
            return principal()
        found = _verify(authenticator)
    except (ValueError, *_REFUSED):
        return None
    if found is None or _identity(found) != st.session_state.get(_IDENTITY_KEY):
        return None
    return found


def _sign_out() -> None:
    at_provider = provider_tokens() is not None
    st.session_state.clear()
    if at_provider:
        st.logout()                                      # redirects: nothing more is rendered
        st.stop()
    st.rerun()


def _render_sign_in(error: str = "") -> NoReturn:
    st.markdown("## Accesso alla piattaforma")
    if error:
        st.error(error)
    if provider_tokens() is not None:                    # signed in at the provider, but not admitted here
        if st.button("Esci", icon=":material/logout:", key="btn_sign_out"):
            _sign_out()
    elif oidc_configured():
        if st.button("Accedi con il provider aziendale", icon=":material/login:", type="primary", key="btn_oidc"):
            st.login()
    with st.form("signin_form", clear_on_submit=True):
        pasted = st.text_input("Token di accesso", type="password", key="signin_token",
                               help="Access token rilasciato dal provider di identità della tua organizzazione.")
        submitted = st.form_submit_button("Accedi")
    if submitted and pasted.strip():
        st.session_state[TOKEN_KEY] = pasted.strip()
        st.rerun()
    st.stop()


def require_sign_in() -> Principal:
    """The verified caller of this run. Without one it shows the sign-in page and stops the script, before anything of
    the application (the database included) is touched."""
    try:
        authenticator = _authenticator()
    except ValueError as exc:
        logger.error("ui_auth_misconfigured reason=%s", exc)
        st.error("Autenticazione non configurata correttamente: controllare le impostazioni AUTH_* nel file .env "
                 "(per un'installazione locale su SQLite: AUTH_MODE=headers).")
        st.stop()
    if isinstance(authenticator, HeaderAuthenticator):
        return principal()
    try:
        found = _verify(authenticator)
    except AuthUnavailable as exc:                       # temporary: keep the token for the next run
        _render_sign_in(str(exc))
    except (AuthenticationFailed, AccessDenied) as exc:
        st.session_state.pop(TOKEN_KEY, None)
        _render_sign_in(str(exc))
    if found is None:
        _render_sign_in()
    _bind_session(found)
    return found


def render_account(caller: Principal) -> None:
    """Who is signed in, and the way out."""
    if isinstance(_authenticator(), HeaderAuthenticator):
        st.caption("Modalità locale: nessuna autenticazione (AUTH_MODE=headers).")
        return
    roles = ", ".join(sorted(ROLE_LABELS[role] for role in caller.roles))
    st.caption(f"Utente `{caller.user_id}` · {roles}")        # a user id never holds a backtick
    if st.button("Esci", icon=":material/logout:", use_container_width=True, key="btn_sign_out"):
        _sign_out()
