"""Dependency injection: who is calling (ADR 0009) and the per-request `ServiceContext`.

- `AUTH_MODE=jwt` (default): `Authorization: Bearer <token>` is verified; tenant, user, reviewer and roles come from its
  claims. `X-Tenant-ID` / `X-Reviewer-ID` are refused (400), so no caller believes a header chose the tenant.
- `AUTH_MODE=headers` (explicit opt-in, SQLite only): the two headers are unauthenticated claims (ADR 0002) and the
  caller is an admin. `X-Tenant-ID` absent means the configured default tenant (`tenant_id=None`, ADR-012); a blank or
  malformed value is a 400 and never falls back. `X-Reviewer-ID` has no default: a write that needs it answers 400.

`allow(permission)` on a route refuses a caller whose role lacks it (403) before anything else runs.
"""
from __future__ import annotations

import dataclasses
from typing import Annotated, Any, Optional

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from api.errors import ApiError
from app.services import auth, identity
from app.services.auth import REVIEWER_PATTERN, TENANT_PATTERN, Permission, Principal
from app.services.context import ServiceContext

bearer_scheme = HTTPBearer(auto_error=False, description="Access token of the identity provider (AUTH_MODE=jwt).")


def get_base_context(request: Request) -> ServiceContext:
    """The process-wide context (repositories, ports, extractor), built once on first use."""
    base: ServiceContext = request.app.state.base_context()
    return base


def _header_tenant(value: Optional[str]) -> Optional[str]:
    if value is not None and not TENANT_PATTERN.fullmatch(value):
        raise ApiError(400, "invalid_tenant_id",
                       "X-Tenant-ID must be 1-64 characters from A-Z a-z 0-9 . _ - (omit it for the default tenant).")
    return value


def _header_reviewer(value: Optional[str]) -> Optional[str]:
    if value is not None and not REVIEWER_PATTERN.fullmatch(value):
        raise ApiError(400, "invalid_reviewer_id", "X-Reviewer-ID is blank or has characters that are not allowed.")
    return value


def get_principal(request: Request,
                  credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(bearer_scheme)],
                  x_tenant_id: Annotated[Optional[str], Header()] = None,
                  x_reviewer_id: Annotated[Optional[str], Header()] = None) -> Principal:
    """The caller of this request (resolved once per request)."""
    authenticator: auth.Authenticator = request.app.state.authenticator()
    if isinstance(authenticator, auth.HeaderAuthenticator):
        return authenticator.principal(_header_tenant(x_tenant_id), _header_reviewer(x_reviewer_id))
    principal = authenticator.principal(None if credentials is None else credentials.credentials)
    if x_tenant_id is not None or x_reviewer_id is not None:
        raise ApiError(400, "identity_header_not_allowed",
                       "X-Tenant-ID and X-Reviewer-ID are not accepted: the access token names the tenant and caller.")
    return principal


Caller = Annotated[Principal, Depends(get_principal)]


def allow(permission: Permission) -> Any:
    """A route dependency: 403 unless the caller's role has `permission`."""

    def check(principal: Caller) -> None:
        auth.require_permission(principal, permission)

    return Depends(check)


def allow_dispatch(principal: Caller, dry_run: bool = True) -> None:
    """A dry run only reads; a real send needs its own permission."""
    auth.require_permission(principal, Permission.ALERTS_READ if dry_run else Permission.ALERTS_SEND)


def get_context(base: Annotated[ServiceContext, Depends(get_base_context)], principal: Caller) -> ServiceContext:
    """The base context for this caller. A blank reviewer (header mode only) stays blank and a service that needs one
    refuses on its own."""
    return dataclasses.replace(base, tenant_id=principal.tenant_id, user_id=principal.user_id,
                               reviewer_id=principal.reviewer_id)


def get_actor_context(ctx: Annotated[ServiceContext, Depends(get_context)]) -> ServiceContext:
    """For endpoints that write on someone's behalf (upload, review save, chat): a reviewer is required (400, only
    possible in header mode), and the id is registered as a user so it can own documents and conversations."""
    if not ctx.reviewer_id:
        raise ApiError(400, "missing_reviewer", "X-Reviewer-ID is required for this request.")
    identity.ensure_user(ctx, ctx.user_id)
    return ctx


Ctx = Annotated[ServiceContext, Depends(get_context)]
ActorCtx = Annotated[ServiceContext, Depends(get_actor_context)]
