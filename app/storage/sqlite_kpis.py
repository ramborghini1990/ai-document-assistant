"""SQLite `KpiSnapshotRepository`: one row of deadline figures per tenant and month (ADR 0014)."""
from __future__ import annotations

from typing import Optional

from app.storage import prepare, rows
from app.storage.connection import connection
from app.storage.protocols import StoredKpiSnapshot
from app.storage.tenancy import resolve_tenant


class SqliteKpiSnapshotRepository:
    def record(self, taken_on: str, *, active: int, overdue: int, due_soon: int,
               tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        values = prepare.kpi_snapshot(taken_on, active, overdue, due_soon)
        with connection() as conn:
            conn.execute(
                "INSERT INTO kpi_snapshots (tenant_id, month, taken_on, active_count, overdue_count, due_soon_count) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(tenant_id, month) DO UPDATE SET taken_on = excluded.taken_on, "
                "active_count = excluded.active_count, overdue_count = excluded.overdue_count, "
                "due_soon_count = excluded.due_soon_count WHERE excluded.taken_on >= kpi_snapshots.taken_on",
                (tenant, *values))

    def get(self, month: str, *, tenant_id: Optional[str] = None) -> Optional[StoredKpiSnapshot]:
        tenant = resolve_tenant(tenant_id)
        key = prepare.month(month)
        with connection() as conn:
            row = conn.execute(f"SELECT {rows.KPI_COLUMNS} FROM kpi_snapshots WHERE tenant_id = ? AND month = ?",
                               (tenant, key)).fetchone()
        return None if row is None else rows.to_kpi_snapshot(row)
