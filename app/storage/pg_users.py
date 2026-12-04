"""PostgreSQL `UserDirectory`: users are scoped per tenant (ADR-012, ADR 0004)."""
from __future__ import annotations

import uuid
from typing import Optional

from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresUserDirectory:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def create(self, *, tenant_id: Optional[str] = None) -> str:
        tenant = resolve_tenant(tenant_id)
        user_id = str(uuid.uuid4())
        with tenant_session(self._connect, tenant) as db:
            db.execute("INSERT INTO users (tenant_id, id) VALUES (%s, %s)", (tenant, user_id))
        return user_id

    def ensure(self, user_id: str, *, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("ensure", "user_id", user_id)
        with tenant_session(self._connect, tenant) as db:
            db.execute("INSERT INTO users (tenant_id, id) VALUES (%s, %s) ON CONFLICT (tenant_id, id) DO NOTHING",
                       (tenant, user_id))
