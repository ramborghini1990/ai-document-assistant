"""SQLite `TenantDirectory` (ADR 0012)."""
from __future__ import annotations

from typing import List

from app.storage.connection import connection


class SqliteTenantDirectory:
    def tenants_with_active_deadlines(self) -> List[str]:
        with connection() as conn:
            found = conn.execute("SELECT DISTINCT tenant_id FROM deadlines WHERE active = 1").fetchall()
        # a row without a tenant (written by a legacy writer since the last start) is skipped, never assigned one
        return sorted(str(r["tenant_id"]) for r in found if str(r["tenant_id"] or "").strip())
