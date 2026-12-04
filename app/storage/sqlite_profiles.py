"""SQLite `ProfileRepository`: one company profile per tenant (ADR 0007)."""
from __future__ import annotations

from typing import Optional

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.protocols import StoredProfile
from app.storage.tenancy import resolve_tenant


class SqliteProfileRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def get(self, *, tenant_id: Optional[str] = None) -> Optional[StoredProfile]:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            row = conn.execute(f"SELECT {rows.PROFILE_COLUMNS} FROM company_profile WHERE tenant_id = ?",
                               (tenant,)).fetchone()
        return None if row is None else rows.to_profile(row)

    def save(self, company_name: str, vat_number: str = "", address: str = "", rsga_name: str = "",
             technical_director: str = "", *, tenant_id: Optional[str] = None) -> StoredProfile:
        tenant = resolve_tenant(tenant_id)
        values = prepare.profile(company_name, vat_number, address, rsga_name, technical_director)
        stamp = format_timestamp(self._clock())
        with connection() as conn:
            conn.execute(
                "INSERT INTO company_profile (tenant_id, company_name, vat_number, address, rsga_name, "
                "technical_director, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id) DO UPDATE SET company_name = excluded.company_name, "
                "vat_number = excluded.vat_number, address = excluded.address, rsga_name = excluded.rsga_name, "
                "technical_director = excluded.technical_director, updated_at = excluded.updated_at",
                (tenant, *values, stamp))
            row = conn.execute(f"SELECT {rows.PROFILE_COLUMNS} FROM company_profile WHERE tenant_id = ?",
                               (tenant,)).fetchone()
        return rows.to_profile(row)
