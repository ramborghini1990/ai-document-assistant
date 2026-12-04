"""PostgreSQL `ProfileRepository`: same contract as `sqlite_profiles.py`."""
from __future__ import annotations

from typing import Optional

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import StorageError
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.protocols import StoredProfile
from app.storage.tenancy import resolve_tenant


class PostgresProfileRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def get(self, *, tenant_id: Optional[str] = None) -> Optional[StoredProfile]:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(f"SELECT {rows.PROFILE_COLUMNS} FROM company_profile WHERE tenant_id = %s",
                             (tenant,)).fetchone()
        return None if row is None else rows.to_profile(row)

    def save(self, company_name: str, vat_number: str = "", address: str = "", rsga_name: str = "",
             technical_director: str = "", *, tenant_id: Optional[str] = None) -> StoredProfile:
        tenant = resolve_tenant(tenant_id)
        values = prepare.profile(company_name, vat_number, address, rsga_name, technical_director)
        stamp = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(
                "INSERT INTO company_profile (tenant_id, company_name, vat_number, address, rsga_name, "
                "technical_director, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id) DO UPDATE SET company_name = EXCLUDED.company_name, "
                "vat_number = EXCLUDED.vat_number, address = EXCLUDED.address, rsga_name = EXCLUDED.rsga_name, "
                "technical_director = EXCLUDED.technical_director, updated_at = EXCLUDED.updated_at "
                f"RETURNING {rows.PROFILE_COLUMNS}",
                (tenant, *values, stamp)).fetchone()
        if row is None:
            raise StorageError("the company profile was not stored")
        return rows.to_profile(row)
