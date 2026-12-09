"""Authentication and authorization of API callers (ADR 0009).

`build_authenticator()` reads `AUTH_*` once per process. In `jwt` mode (the default) a caller is whoever the verified
bearer token says; in `headers` mode (explicit opt-in, SQLite only) the identity headers are trusted as before
(ADR 0002) and the caller is an admin. The roles and what they allow live in `app/domain/auth.py`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional, Union

from app.auth.verifier import (JwksKeySource, KeySource, KeysUnavailable, StaticKeySource, TokenRejected,
                               TokenVerifier)
from app.config import get_auth_mode, get_database_url, get_jwt_settings, get_ui_id_token_audience
from app.domain.auth import (REVIEWER_PATTERN, TENANT_PATTERN, ClaimMapping, ClaimsRejected, Permission, Principal,
                             Role, principal_from_claims)
from app.services.errors import AccessDenied, AuthenticationFailed, AuthUnavailable

logger = logging.getLogger(__name__)

__all__ = ["REVIEWER_PATTERN", "TENANT_PATTERN", "Authenticator", "HeaderAuthenticator", "Permission", "Principal",
           "Role", "TokenAuthenticator", "UiAuthenticator", "build_authenticator", "build_ui_authenticator",
           "require_permission"]


@dataclass(frozen=True)
class HeaderAuthenticator:
    """`AUTH_MODE=headers`: nothing is verified. For tests and a single-machine SQLite install."""

    def principal(self, tenant_id: Optional[str], reviewer_id: Optional[str]) -> Principal:
        who = reviewer_id or ""
        return Principal(tenant_id=tenant_id, user_id=who, reviewer_id=who, roles=frozenset({Role.ADMIN}))


@dataclass(frozen=True)
class TokenAuthenticator:
    verifier: TokenVerifier
    claims: ClaimMapping

    def principal(self, token: Optional[str]) -> Principal:
        """Raises `AuthenticationFailed` (no valid token), `AccessDenied` (a valid token that identifies no authorized
        caller) or `AuthUnavailable` (the keys cannot be obtained)."""
        if not token:
            raise AuthenticationFailed("Token di accesso mancante.")
        try:
            verified = self.verifier.verify(token)
        except TokenRejected as exc:
            logger.warning("token_rejected reason=%s", exc)
            raise AuthenticationFailed("Token di accesso non valido o scaduto.") from None
        except KeysUnavailable:
            raise AuthUnavailable("Servizio di autenticazione non disponibile.") from None
        try:
            return principal_from_claims(verified, self.claims)
        except ClaimsRejected as exc:
            logger.warning("claims_rejected reason=%s", exc)        # names the claim, never its value
            raise AccessDenied("Il token non identifica un utente autorizzato.") from None


Authenticator = Union[HeaderAuthenticator, TokenAuthenticator]


@dataclass(frozen=True)
class UiAuthenticator:
    """`AUTH_MODE=jwt` in the web UI (ADR 0013). `access` is the API's verification; `id_token` exists only with
    `AUTH_UI_ID_TOKEN_AUDIENCE`, for a provider whose access tokens are opaque."""

    access: TokenAuthenticator
    id_token: Optional[TokenAuthenticator] = None

    def from_pasted(self, token: Optional[str]) -> Principal:
        """A token typed into the sign-in form: an access token, exactly as the API would accept it."""
        return self.access.principal(token)

    def from_provider(self, access_token: Optional[str], id_token: Optional[str]) -> Principal:
        """The tokens of an OIDC sign-in. The ID token is read only when the access token is not a JWT at all: a JWT
        that is expired, foreign or without usable claims is refused, never replaced."""
        if self.id_token is None or (access_token is not None and access_token.count(".") == 2):
            return self.access.principal(access_token)
        return self.id_token.principal(id_token)


def _token_authenticators(*audiences: Optional[str]) -> List[TokenAuthenticator]:
    """One authenticator per audience (`None` = `AUTH_AUDIENCE`), sharing the keys, so one JWKS cache."""
    settings = get_jwt_settings()
    claims = ClaimMapping(tenant_claim=settings.tenant_claim, static_tenant_id=settings.static_tenant_id,
                          user_claim=settings.user_claim, role_claim=settings.role_claim)
    keys: KeySource
    if settings.public_key_file is not None:
        keys = StaticKeySource(settings.public_key_file, settings.algorithms)
    else:
        assert settings.jwks_url is not None                       # get_jwt_settings: exactly one of the two
        keys = JwksKeySource(settings.jwks_url)
    return [TokenAuthenticator(TokenVerifier(
        keys, issuer=settings.issuer, audience=settings.audience if audience is None else audience,
        algorithms=settings.algorithms, leeway_seconds=settings.leeway_seconds), claims) for audience in audiences]


def build_authenticator() -> Authenticator:
    """Raises `ValueError` for missing, contradictory or unusable settings: no process starts half-configured.
    Header mode is refused when `DATABASE_URL` is set. Building contacts no server."""
    if get_auth_mode() == "headers":
        if get_database_url() is not None:
            raise ValueError("AUTH_MODE=headers is refused when DATABASE_URL is set: a PostgreSQL deployment needs "
                             "AUTH_MODE=jwt.")
        logger.warning("auth_header_mode: identities are trusted without verification; keep this process on localhost")
        return HeaderAuthenticator()
    return _token_authenticators(None)[0]


def build_ui_authenticator() -> Union[HeaderAuthenticator, UiAuthenticator]:
    """`build_authenticator` for the web UI, with the optional ID token audience. Same errors."""
    if get_auth_mode() == "headers":
        header = build_authenticator()
        assert isinstance(header, HeaderAuthenticator)
        return header
    id_audience = get_ui_id_token_audience()
    if id_audience is None:
        return UiAuthenticator(_token_authenticators(None)[0])
    access, by_id_token = _token_authenticators(None, id_audience)
    return UiAuthenticator(access, by_id_token)


def require_permission(principal: Principal, permission: Permission) -> None:
    if not principal.can(permission):
        logger.warning("permission_denied permission=%s roles=%s", permission.value,
                       ",".join(sorted(r.value for r in principal.roles)))
        raise AccessDenied("Operazione non consentita per il tuo ruolo.")
