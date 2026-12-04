"""PostgreSQL `DeadlineRepository`: same contract as `sqlite_deadlines.py`."""
from __future__ import annotations

from typing import Iterable, List, Optional, Sequence

from app.storage import prepare, rows
from app.storage.errors import DeadlineIdConflict
from app.storage.pg_connection import Connect, allow_cross_tenant_count, connection, tenant_session
from app.storage.protocols import StoredDeadline
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresDeadlineRepository:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def upsert(self, deadline_id: str, module_id: str, schema_name: str, field_name: str, description: str,
               due_date: str, thresholds: Sequence[int], *, source_document: Optional[str] = None,
               source_page: Optional[int] = None, source_document_id: Optional[str] = None,
               tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        limits = prepare.deadline(deadline_id, module_id, schema_name, field_name, description, due_date, thresholds,
                                  source_document, source_page, source_document_id)
        with tenant_session(self._connect, tenant) as db:
            # one statement: no row comes back when the tenant guard skipped the update of someone else's id
            written = db.execute(
                "INSERT INTO deadlines (id, module_id, schema_name, field_name, description, due_date, thresholds, "
                "source_document, source_page, source_document_id, tenant_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET due_date = EXCLUDED.due_date, description = EXCLUDED.description, "
                "thresholds = EXCLUDED.thresholds, active = TRUE "
                "WHERE deadlines.tenant_id = EXCLUDED.tenant_id RETURNING id",
                (deadline_id, module_id, schema_name, field_name, description, due_date, limits, source_document,
                 source_page, source_document_id, tenant)).fetchone()
            if written is None:
                raise DeadlineIdConflict(f"deadline id {deadline_id!r} is owned by another tenant")

    def list_active(self, *, tenant_id: Optional[str] = None) -> List[StoredDeadline]:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                f"SELECT {rows.DEADLINE_COLUMNS} FROM deadlines WHERE active AND tenant_id = %s "
                "ORDER BY due_date ASC, seq ASC", (tenant,)).fetchall()
        return [rows.to_deadline(r) for r in found]

    def deactivate_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("deactivate_for_document", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            return int(db.execute(
                "UPDATE deadlines SET active = FALSE WHERE active AND source_document_id = %s AND tenant_id = %s",
                (document_id, tenant)).rowcount)

    def deactivate_missing(self, keep_ids: Iterable[str], document_ids: Iterable[str], *,
                           tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        scope = prepare.scope_ids("deactivate_missing", "document_ids", document_ids)
        keep = list(keep_ids)
        if not scope:
            return 0
        with tenant_session(self._connect, tenant) as db:
            return int(db.execute(
                "UPDATE deadlines SET active = FALSE WHERE active AND tenant_id = %s "
                "AND source_document_id = ANY(%s::text[]) AND NOT (id = ANY(%s::text[]))",
                (tenant, scope, keep)).rowcount)

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            return int(db.execute("UPDATE deadlines SET active = FALSE WHERE active AND tenant_id = %s",
                                  (tenant,)).rowcount)

    def count_active_other_tenants(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            allow_cross_tenant_count(db)             # the one read across tenants (ADR 0010): only the number leaves
            row = db.execute("SELECT COUNT(*) AS total FROM deadlines WHERE active AND tenant_id <> %s",
                             (tenant,)).fetchone()
        return 0 if row is None else int(row["total"])
