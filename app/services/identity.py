"""Caller identity for adapters that have no session (the API): a user id supplied by the caller must exist before
it can own a document. Ids are opaque and live in the backend's `UserDirectory` (ADR 0004)."""
from __future__ import annotations

from app.services.context import ServiceContext


def ensure_user(ctx: ServiceContext, user_id: str) -> None:
    """Register `user_id` when it is new; a no-op otherwise. Raises `ValueError` for a blank id (never defaulted)."""
    ctx.repos.users.ensure(user_id, tenant_id=ctx.tenant_id)
