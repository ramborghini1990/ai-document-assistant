"""Driving the Streamlit module signed in (ADR 0013). Offline: tokens come from `auth_support`, the OIDC session of
Streamlit is replaced by two functions of `app.ui.sign_in`."""
from pathlib import Path
from typing import Any, Dict, Optional, Set

import streamlit as st
from streamlit.testing.v1 import AppTest

from app.ui import sign_in
from auth_support import AUDIENCE, ISSUER, token, write_public_key

APP = Path(__file__).resolve().parent.parent / "app" / "ui" / "streamlit_app.py"
HUB, PROFILE, CHAT, EXTRACT, ALERTS = [
    ":material/folder_open:  Area Documentale & Pipeline",
    ":material/business:  Profilo Anagrafico & Utente",
    ":material/chat:  Chat Documentale",
    ":material/analytics:  Estrazione & Revisione",
    ":material/notifications_active:  Avvisi",
]


def use_jwt(monkeypatch: Any, folder: Path) -> None:
    """`AUTH_MODE=jwt` with a local key file and no OIDC section, whatever the developer's `secrets.toml` says."""
    st.cache_resource.clear()
    for name, value in {"AUTH_ISSUER": ISSUER, "AUTH_AUDIENCE": AUDIENCE,
                        "AUTH_PUBLIC_KEY_FILE": str(write_public_key(folder))}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sign_in, "oidc_configured", lambda: False)
    monkeypatch.setattr(sign_in, "provider_tokens", lambda: None)


def open_app(access_token: Optional[str] = None, state: Optional[Dict[str, Any]] = None) -> AppTest:
    at = AppTest.from_file(str(APP), default_timeout=120)
    if access_token is not None:
        at.session_state[sign_in.TOKEN_KEY] = access_token
    for key, value in (state or {}).items():
        at.session_state[key] = value
    return run(at)


def signed_in(role: str, *, tenant: str = "default", sub: str = "ana",
              state: Optional[Dict[str, Any]] = None) -> AppTest:
    return open_app(token(role=role, tenant_id=tenant, sub=sub), state)


def run(at: AppTest) -> AppTest:
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def go(at: AppTest, page: str) -> AppTest:
    at.sidebar.radio(key="workspace_page").set_value(page)
    return run(at)


def click(at: AppTest, label: str) -> AppTest:
    next(b for b in at.button if b.label == label).click()
    return run(at)


def buttons(at: AppTest) -> Set[str]:
    return {b.label for b in at.button}


def pages(at: AppTest) -> Set[str]:
    return set(at.sidebar.radio(key="workspace_page").options) if at.sidebar.radio else set()


def screen(at: AppTest) -> str:
    """Every text on screen, for "this never appears" checks."""
    elements = list(at.markdown) + list(at.caption) + list(at.error) + list(at.warning) + list(at.info) \
        + list(at.success) + list(at.title) + list(at.subheader)
    return " ".join(str(e.value) for e in elements)
