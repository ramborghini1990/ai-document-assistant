"""Caller identity for adapters that have no session (the API): a user id supplied by the caller must exist before
it can own a document. Ids are opaque; the `users` table carries no tenant (ADR 0001 follow-up)."""
from __future__ import annotations

from app.config import get_default_tenant_id
from app.services import adapters
from app.services.context import ServiceContext
from app.storage.tenancy import resolve_tenant


def ensure_user(ctx: ServiceContext, user_id: str) -> None:
    """Register `user_id` when it is new; a no-op otherwise. Raises `ValueError` for a blank id (never defaulted)."""
    adapters.ensure_user(user_id)


def is_default_tenant(ctx: ServiceContext) -> bool:
    """True when the context runs under the configured default tenant (an unset tenant is the default). Used to keep
    the installation-wide stores (profile, recipients, conversations) away from other tenants until they are scoped."""
    return resolve_tenant(ctx.tenant_id) == get_default_tenant_id()
