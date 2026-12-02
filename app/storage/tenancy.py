"""Tenant resolution (ADR-012): every repository call carries a tenant id."""
from __future__ import annotations

from typing import Optional

from app.config import get_default_tenant_id


def resolve_tenant(tenant_id: Optional[str] = None) -> str:
    """`None` means the configured default tenant (single-company installs).

    A blank value is a caller bug and raises: it never silently falls back to the default tenant.
    """
    if tenant_id is None:
        return get_default_tenant_id()
    if not isinstance(tenant_id, str) or not tenant_id.strip():
        raise ValueError("tenant_id must be a non-empty string (or None for the default tenant)")
    return tenant_id
