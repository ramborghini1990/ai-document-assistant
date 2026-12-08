"""PostgreSQL `TenantDirectory` (ADR 0012): same contract as `sqlite_tenants.py`.

The one answer that names tenants. It binds no tenant and uses the read-only exception of ADR 0010: while the flag is
set, the active deadlines of every tenant can be read, never written. Only the tenant ids are selected.
"""
from __future__ import annotations

from typing import List

from app.storage.pg_connection import Connect, allow_cross_tenant_count, connection


class PostgresTenantDirectory:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def tenants_with_active_deadlines(self) -> List[str]:
        with self._connect() as db:
            allow_cross_tenant_count(db)
            found = db.execute("SELECT DISTINCT tenant_id FROM deadlines WHERE active").fetchall()
        return sorted(str(r["tenant_id"]) for r in found if str(r["tenant_id"]).strip())
