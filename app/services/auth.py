"""Authentication and authorization of API callers (ADR 0009).

`build_authenticator()` reads `AUTH_*` once per process. In `jwt` mode (the default) a caller is whoever the verified
bearer token says; in `headers` mode (explicit opt-in, SQLite only) the identity headers are trusted as before
(ADR 0002) and the caller is an admin. The roles and what they allow live in `app/domain/auth.py`.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional, Union

from app.auth.verifier import (JwksKeySource, KeySource, KeysUnavailable, StaticKeySource, TokenRejected,
                               TokenVerifier)
from app.config import get_auth_mode, get_database_url, get_jwt_settings
from app.domain.auth import (REVIEWER_PATTERN, TENANT_PATTERN, ClaimMapping, ClaimsRejected, Permission, Principal,
                             Role, principal_from_claims)
from app.services.errors import AccessDenied, AuthenticationFailed, AuthUnavailable

logger = logging.getLogger(__name__)

__all__ = ["REVIEWER_PATTERN", "TENANT_PATTERN", "Authenticator", "HeaderAuthenticator", "Permission", "Principal",
           "TokenAuthenticator", "build_authenticator", "require_permission"]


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


def build_authenticator() -> Authenticator:
    """Raises `ValueError` for missing, contradictory or unusable settings: the API must not start half-configured.
    Header mode is refused when `DATABASE_URL` is set. Building contacts no server."""
    if get_auth_mode() == "headers":
        if get_database_url() is not None:
            raise ValueError("AUTH_MODE=headers is refused when DATABASE_URL is set: a PostgreSQL deployment needs "
                             "AUTH_MODE=jwt.")
        logger.warning("auth_header_mode: identity headers are trusted without verification; keep the API on localhost")
        return HeaderAuthenticator()
    settings = get_jwt_settings()
    claims = ClaimMapping(tenant_claim=settings.tenant_claim, static_tenant_id=settings.static_tenant_id,
                          user_claim=settings.user_claim, role_claim=settings.role_claim)
    keys: KeySource
    if settings.public_key_file is not None:
        keys = StaticKeySource(settings.public_key_file, settings.algorithms)
    else:
        assert settings.jwks_url is not None                       # get_jwt_settings: exactly one of the two
        keys = JwksKeySource(settings.jwks_url)
    verifier = TokenVerifier(keys, issuer=settings.issuer, audience=settings.audience,
                             algorithms=settings.algorithms, leeway_seconds=settings.leeway_seconds)
    return TokenAuthenticator(verifier, claims)


def require_permission(principal: Principal, permission: Permission) -> None:
    if not principal.can(permission):
        logger.warning("permission_denied permission=%s roles=%s", permission.value,
                       ",".join(sorted(r.value for r in principal.roles)))
        raise AccessDenied("Operazione non consentita per il tuo ruolo.")
