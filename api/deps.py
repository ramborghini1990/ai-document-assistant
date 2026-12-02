"""Dependency injection: the per-request `ServiceContext` and the identity headers.

- `X-Tenant-ID`: absent means the configured default tenant (the context carries `tenant_id=None`, ADR-012). A blank or
  malformed value is a 400 and never falls back to the default.
- `X-Reviewer-ID`: the audit identity. It has no default and no fallback: a write that needs it answers 400 without
  reaching a service. Both headers are unauthenticated claims (ADR 0002): run behind a trusted gateway or localhost.
"""
from __future__ import annotations

import dataclasses
import re
from typing import Annotated, Optional

from fastapi import Depends, Header, Request

from api.errors import ApiError
from app.services import identity
from app.services.context import ServiceContext

TENANT_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
REVIEWER_PATTERN = re.compile(r"[A-Za-z0-9._@:-]{1,128}")


def get_base_context(request: Request) -> ServiceContext:
    """The process-wide context (repositories, ports, extractor), built once on first use."""
    base: ServiceContext = request.app.state.base_context()
    return base


def get_tenant_id(x_tenant_id: Annotated[Optional[str], Header()] = None) -> Optional[str]:
    if x_tenant_id is None:
        return None
    if not TENANT_PATTERN.fullmatch(x_tenant_id):
        raise ApiError(400, "invalid_tenant_id",
                       "X-Tenant-ID must be 1-64 characters from A-Z a-z 0-9 . _ - (omit it for the default tenant).")
    return x_tenant_id


def get_reviewer_id(x_reviewer_id: Annotated[Optional[str], Header()] = None) -> Optional[str]:
    if x_reviewer_id is None:
        return None
    if not REVIEWER_PATTERN.fullmatch(x_reviewer_id):
        raise ApiError(400, "invalid_reviewer_id", "X-Reviewer-ID is blank or has characters that are not allowed.")
    return x_reviewer_id


def get_context(base: Annotated[ServiceContext, Depends(get_base_context)],
                tenant_id: Annotated[Optional[str], Depends(get_tenant_id)],
                reviewer_id: Annotated[Optional[str], Depends(get_reviewer_id)]) -> ServiceContext:
    """Tenant from the header; the reviewer, when sent, is also the user. Without it both stay blank and a service
    that needs a reviewer refuses on its own."""
    who = reviewer_id or ""
    return dataclasses.replace(base, tenant_id=tenant_id, user_id=who, reviewer_id=who)


def get_actor_context(ctx: Annotated[ServiceContext, Depends(get_context)]) -> ServiceContext:
    """For endpoints that write on someone's behalf (upload, review save, chat): `X-Reviewer-ID` is required (400),
    and the id is registered as a user so it can own documents and conversations."""
    if not ctx.reviewer_id:
        raise ApiError(400, "missing_reviewer", "X-Reviewer-ID is required for this request.")
    identity.ensure_user(ctx, ctx.user_id)
    return ctx


def require_default_tenant(ctx: Annotated[ServiceContext, Depends(get_context)]) -> None:
    """Gate for endpoints on installation-wide stores (alerts, company profile, conversations, reports that embed the
    profile): they have no `tenant_id` yet (ADR 0001 follow-ups), so any other tenant is refused rather than served
    another tenant's data."""
    if not identity.is_default_tenant(ctx):
        raise ApiError(403, "tenant_not_supported",
                       "This resource is installation-wide and is only available to the default tenant.")


Ctx = Annotated[ServiceContext, Depends(get_context)]
ActorCtx = Annotated[ServiceContext, Depends(get_actor_context)]
DefaultTenantOnly = Depends(require_default_tenant)
