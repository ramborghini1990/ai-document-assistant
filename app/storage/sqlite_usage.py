"""SQLite `ModelUsageRepository`: one counter per tenant, month and kind of model operation (ADR 0021)."""
from __future__ import annotations

from typing import Optional

from app.storage import prepare
from app.storage.connection import connection
from app.storage.tenancy import resolve_tenant

_ADD = ("INSERT INTO model_usage (tenant_id, period, kind, used) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(tenant_id, period, kind) DO UPDATE SET used = used + excluded.used")
# The WHERE is evaluated on the stored row under SQLite's write lock: the check and the add are one step.
_ADD_WITHIN = _ADD + " WHERE used + excluded.used <= ?"


class SqliteModelUsageRepository:
    def reserve(self, period: str, kind: str, units: int, *, limit: Optional[int],
                tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        key = prepare.usage_change(period, kind, units)
        bound = prepare.usage_limit(limit)
        if bound is None:
            with connection() as conn:
                conn.execute(_ADD, (tenant, *key[:2], key[2]))
            return True
        if key[2] > bound:                  # a first insert has no stored row for the WHERE to check
            return False
        with connection() as conn:
            return conn.execute(_ADD_WITHIN, (tenant, *key[:2], key[2], bound)).rowcount == 1

    def release(self, period: str, kind: str, units: int, *, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        key = prepare.usage_change(period, kind, units)
        with connection() as conn:
            conn.execute("UPDATE model_usage SET used = CASE WHEN used > ? THEN used - ? ELSE 0 END "
                         "WHERE tenant_id = ? AND period = ? AND kind = ?", (key[2], key[2], tenant, key[0], key[1]))

    def used(self, period: str, kind: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        key = prepare.usage_change(period, kind, 1)
        with connection() as conn:
            row = conn.execute("SELECT used FROM model_usage WHERE tenant_id = ? AND period = ? AND kind = ?",
                               (tenant, key[0], key[1])).fetchone()
        return 0 if row is None else int(row["used"])
