"""PostgreSQL `ModelUsageRepository`: same contract as `sqlite_usage.py` (ADR 0021)."""
from __future__ import annotations

from typing import Optional

from app.storage import prepare
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.tenancy import resolve_tenant

_ADD = ("INSERT INTO model_usage (tenant_id, period, kind, used) VALUES (%s, %s, %s, %s) "
        "ON CONFLICT (tenant_id, period, kind) DO UPDATE SET used = model_usage.used + EXCLUDED.used")
# `ON CONFLICT DO UPDATE` locks the conflicting row and evaluates the WHERE on its latest version: concurrent
# reservations queue on the row, and the check and the add are one step.
_ADD_WITHIN = _ADD + " WHERE model_usage.used + EXCLUDED.used <= %s"


class PostgresModelUsageRepository:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def reserve(self, period: str, kind: str, units: int, *, limit: Optional[int],
                tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        key = prepare.usage_change(period, kind, units)
        bound = prepare.usage_limit(limit)
        if bound is not None and key[2] > bound:     # a first insert has no stored row for the WHERE to check
            return False
        with tenant_session(self._connect, tenant) as db:
            if bound is None:
                db.execute(_ADD, (tenant, key[0], key[1], key[2]))
                return True
            return db.execute(_ADD_WITHIN, (tenant, key[0], key[1], key[2], bound)).rowcount == 1

    def release(self, period: str, kind: str, units: int, *, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        key = prepare.usage_change(period, kind, units)
        with tenant_session(self._connect, tenant) as db:
            db.execute("UPDATE model_usage SET used = CASE WHEN used > %s THEN used - %s ELSE 0 END "
                       "WHERE tenant_id = %s AND period = %s AND kind = %s", (key[2], key[2], tenant, key[0], key[1]))

    def used(self, period: str, kind: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        key = prepare.usage_change(period, kind, 1)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute("SELECT used FROM model_usage WHERE tenant_id = %s AND period = %s AND kind = %s",
                             (tenant, key[0], key[1])).fetchone()
        return 0 if row is None else int(row["used"])
