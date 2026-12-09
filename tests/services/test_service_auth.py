"""The authentication use-cases (ADR 0009): building the authenticator from the settings, turning a token into a
`Principal`, and the permission check. Offline."""
import pytest

from app.domain.auth import Permission, Principal, Role
from app.services import auth
from app.services.errors import AccessDenied, AuthenticationFailed, AuthUnavailable
from auth_support import AUDIENCE, ISSUER, token, write_public_key


@pytest.fixture
def jwt_env(monkeypatch, tmp_path):
    for name, value in {"AUTH_ISSUER": ISSUER, "AUTH_AUDIENCE": AUDIENCE,
                        "AUTH_PUBLIC_KEY_FILE": str(write_public_key(tmp_path))}.items():
        monkeypatch.setenv(name, value)
    return monkeypatch


@pytest.mark.offline
def test_a_valid_token_becomes_a_principal(jwt_env):
    subject = auth.build_authenticator()
    assert isinstance(subject, auth.TokenAuthenticator)
    assert subject.principal(token(sub="ana", tenant_id="acme", role="auditor")) \
        == Principal("acme", "ana", "ana", frozenset({Role.AUDITOR}))


@pytest.mark.offline
@pytest.mark.parametrize("value", [None, "", "garbage"])
def test_missing_or_invalid_token_is_authentication_failed(jwt_env, value):
    with pytest.raises(AuthenticationFailed):
        auth.build_authenticator().principal(value)


@pytest.mark.offline
@pytest.mark.parametrize("changes", [{"tenant_id": ...}, {"role": "guest"}, {"sub": "bad id"}])
def test_a_verified_token_with_unusable_claims_is_access_denied(jwt_env, changes):
    with pytest.raises(AccessDenied):
        auth.build_authenticator().principal(token(**changes))


@pytest.mark.offline
def test_neither_errors_nor_logs_repeat_the_token_or_its_claims(jwt_env, caplog):
    subject = auth.build_authenticator()
    caplog.set_level("DEBUG")
    for value in (token(sub="private-subject", role="private-role"), token(iss="https://private.example.test")):
        with pytest.raises((AccessDenied, AuthenticationFailed)) as caught:
            subject.principal(value)
        for text in (str(caught.value), caplog.text):
            assert value not in text and "private" not in text


@pytest.mark.offline
def test_unavailable_keys_are_auth_unavailable(jwt_env, monkeypatch):
    monkeypatch.delenv("AUTH_PUBLIC_KEY_FILE")
    monkeypatch.setenv("AUTH_JWKS_URL", "http://127.0.0.1:1/certs")          # nothing listens on port 1
    subject = auth.build_authenticator()                                     # building fetches nothing
    with pytest.raises(AuthUnavailable):
        subject.principal(token(kid="k1"))


@pytest.mark.offline
def test_unset_auth_mode_needs_the_jwt_settings():
    with pytest.raises(ValueError, match="AUTH_ISSUER"):
        auth.build_authenticator()


@pytest.mark.offline
def test_authenticator_refuses_both_or_neither_key_source(jwt_env):
    jwt_env.setenv("AUTH_JWKS_URL", "https://idp.example.test/certs")
    with pytest.raises(ValueError, match="exactly one"):
        auth.build_authenticator()
    jwt_env.delenv("AUTH_JWKS_URL")
    jwt_env.delenv("AUTH_PUBLIC_KEY_FILE")
    with pytest.raises(ValueError, match="exactly one"):
        auth.build_authenticator()


@pytest.mark.offline
@pytest.mark.parametrize("value", ["HS256", "none", "RS256,HS256", "rs256"])
def test_symmetric_or_none_algorithm_setting_is_refused(jwt_env, value):
    jwt_env.setenv("AUTH_ALGORITHMS", value)
    with pytest.raises(ValueError, match="algorithms"):
        auth.build_authenticator()


@pytest.mark.offline
def test_an_unusable_static_tenant_stops_the_start(jwt_env):
    jwt_env.setenv("AUTH_STATIC_TENANT_ID", "not a tenant")
    with pytest.raises(ValueError, match="tenant"):
        auth.build_authenticator()


@pytest.mark.offline
def test_header_principal_is_admin_with_unchanged_identity(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "headers")
    subject = auth.build_authenticator()
    assert isinstance(subject, auth.HeaderAuthenticator)
    assert subject.principal(None, None) == Principal(None, "", "", frozenset({Role.ADMIN}))
    assert subject.principal("acme", "ana") == Principal("acme", "ana", "ana", frozenset({Role.ADMIN}))


@pytest.mark.offline
@pytest.mark.parametrize("url", ["postgresql://app@db.invalid/app", "", "sqlite:///x"])
def test_header_mode_with_database_url_is_refused(monkeypatch, url):
    monkeypatch.setenv("AUTH_MODE", "headers")
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(ValueError, match="DATABASE_URL"):
        auth.build_authenticator()


@pytest.mark.offline
def test_for_principal_binds_tenant_user_and_reviewer(ctx):
    """The one way an adapter (API, UI) turns a verified caller into the context a use-case runs in."""
    bound = ctx.for_principal(Principal("acme", "ana", "ana", frozenset({Role.RSGA})))
    assert (bound.tenant_id, bound.user_id, bound.reviewer_id) == ("acme", "ana", "ana")
    assert bound.repos is ctx.repos and bound.index is ctx.index
    local = ctx.for_principal(Principal(None, "", "", frozenset({Role.ADMIN})))      # header mode without ids
    assert (local.tenant_id, local.user_id, local.reviewer_id) == (None, "", "")


# ----------------------------------------------------------------------------- sign-in of the web UI (ADR 0013)
CLIENT_ID = "document-platform-ui"


@pytest.mark.offline
def test_the_ui_verifies_the_access_token_like_the_api(jwt_env):
    subject = auth.build_ui_authenticator()
    access = token(sub="ana", role="rsga")
    assert subject.from_provider(access, None).roles == frozenset({Role.RSGA})
    assert subject.from_pasted(access).user_id == "ana"


@pytest.mark.offline
@pytest.mark.parametrize("access", [None, "", "opaque-access-token"])
def test_without_the_opt_in_an_id_token_is_never_used(jwt_env, access):
    id_token = token(aud=CLIENT_ID)
    with pytest.raises(AuthenticationFailed):
        auth.build_ui_authenticator().from_provider(access, id_token)


@pytest.mark.offline
@pytest.mark.parametrize("access", [None, "", "opaque-access-token", "a.b.c.d.e"])
def test_the_configured_id_token_stands_in_for_an_opaque_access_token(jwt_env, access):
    jwt_env.setenv("AUTH_UI_ID_TOKEN_AUDIENCE", CLIENT_ID)
    principal = auth.build_ui_authenticator().from_provider(access, token(aud=CLIENT_ID, sub="ana", role="viewer"))
    assert (principal.user_id, principal.roles) == ("ana", frozenset({Role.VIEWER}))


@pytest.mark.offline
@pytest.mark.parametrize("changes, error", [({"exp": 1}, AuthenticationFailed),
                                            ({"aud": "someone-else"}, AuthenticationFailed),
                                            ({"role": "guest"}, AccessDenied)])
def test_a_jwt_access_token_that_is_refused_is_never_replaced_by_the_id_token(jwt_env, changes, error):
    jwt_env.setenv("AUTH_UI_ID_TOKEN_AUDIENCE", CLIENT_ID)
    with pytest.raises(error):
        auth.build_ui_authenticator().from_provider(token(**changes), token(aud=CLIENT_ID))


@pytest.mark.offline
def test_the_id_token_must_name_the_configured_client(jwt_env):
    jwt_env.setenv("AUTH_UI_ID_TOKEN_AUDIENCE", CLIENT_ID)
    with pytest.raises(AuthenticationFailed):
        auth.build_ui_authenticator().from_provider(None, token(aud="another-app"))


@pytest.mark.offline
def test_a_pasted_id_token_is_refused_even_with_the_opt_in(jwt_env):
    jwt_env.setenv("AUTH_UI_ID_TOKEN_AUDIENCE", CLIENT_ID)
    with pytest.raises(AuthenticationFailed):
        auth.build_ui_authenticator().from_pasted(token(aud=CLIENT_ID))


@pytest.mark.offline
def test_a_blank_id_token_audience_stops_the_start(jwt_env):
    jwt_env.setenv("AUTH_UI_ID_TOKEN_AUDIENCE", "  ")
    with pytest.raises(ValueError, match="AUTH_UI_ID_TOKEN_AUDIENCE"):
        auth.build_ui_authenticator()


@pytest.mark.offline
def test_the_ui_in_header_mode_is_the_header_authenticator(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "headers")
    assert isinstance(auth.build_ui_authenticator(), auth.HeaderAuthenticator)


@pytest.mark.offline
def test_require_permission_raises_access_denied():
    viewer = Principal("default", "ana", "ana", frozenset({Role.VIEWER}))
    auth.require_permission(viewer, Permission.READ)
    with pytest.raises(AccessDenied):
        auth.require_permission(viewer, Permission.DOCUMENTS_WRITE)
