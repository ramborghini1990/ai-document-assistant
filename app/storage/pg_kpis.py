"""PostgreSQL `KpiSnapshotRepository`: same contract as `sqlite_kpis.py`."""
from __future__ import annotations

from typing import Optional

from app.storage import prepare, rows
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.protocols import StoredKpiSnapshot
from app.storage.tenancy import resolve_tenant


class PostgresKpiSnapshotRepository:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def record(self, taken_on: str, *, active: int, overdue: int, due_soon: int,
               tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        values = prepare.kpi_snapshot(taken_on, active, overdue, due_soon)
        with tenant_session(self._connect, tenant) as db:
            db.execute(
                "INSERT INTO kpi_snapshots (tenant_id, month, taken_on, active_count, overdue_count, due_soon_count) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (tenant_id, month) DO UPDATE SET "
                "taken_on = EXCLUDED.taken_on, active_count = EXCLUDED.active_count, "
                "overdue_count = EXCLUDED.overdue_count, due_soon_count = EXCLUDED.due_soon_count "
                "WHERE EXCLUDED.taken_on >= kpi_snapshots.taken_on",
                (tenant, *values))

    def get(self, month: str, *, tenant_id: Optional[str] = None) -> Optional[StoredKpiSnapshot]:
        tenant = resolve_tenant(tenant_id)
        key = prepare.month(month)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(f"SELECT {rows.KPI_COLUMNS} FROM kpi_snapshots WHERE tenant_id = %s AND month = %s",
                             (tenant, key)).fetchone()
        return None if row is None else rows.to_kpi_snapshot(row)
