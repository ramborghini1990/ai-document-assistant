"""SQLite `DeadlineRepository`: tenant-scoped deadlines, same semantics as `app.alerts.store`."""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

from app.domain.models import ExtractionResult
from app.storage import prepare, rows
from app.storage.connection import connection, write_connection
from app.storage.errors import DeadlineIdConflict, ResultConflict
from app.storage.protocols import DeadlineWrite, StoredDeadline
from app.storage.sqlite_documents import require_live
from app.storage.sqlite_extractions import read_results
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text

Values = Tuple[str, str, str, str, str, str, str, Optional[str], Optional[int], Optional[str]]


def _values(item: DeadlineWrite, limits: str) -> Values:
    return (item.deadline_id, item.module_id, item.schema_name, item.field_name, item.description, item.due_date,
            limits, item.source_document, item.source_page, item.source_document_id)


def _upsert(conn: sqlite3.Connection, tenant: str, values: Values) -> None:
    conn.execute(
        """
        INSERT INTO deadlines (
            id, module_id, schema_name, field_name, description, due_date, thresholds, source_document,
            source_page, source_document_id, tenant_id, active
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(id) DO UPDATE SET
            due_date = excluded.due_date,
            description = excluded.description,
            thresholds = excluded.thresholds,
            active = 1
        WHERE deadlines.tenant_id = excluded.tenant_id
        """,
        (*values, tenant),
    )
    owner_row = conn.execute("SELECT tenant_id FROM deadlines WHERE id = ?", (values[0],)).fetchone()
    if owner_row is None or owner_row["tenant_id"] != tenant:
        # the UPDATE was skipped by the tenant guard: the row belongs to someone else (or to nobody yet)
        raise DeadlineIdConflict(f"deadline id {values[0]!r} is owned by another tenant")


def _deactivate_missing(conn: sqlite3.Connection, tenant: str, scope: Sequence[str], keep: Sequence[str]) -> int:
    sql = (f"UPDATE deadlines SET active = 0 WHERE active = 1 AND tenant_id = ? "
           f"AND source_document_id IN ({','.join('?' * len(scope))})")
    params: List[Any] = [tenant, *scope]
    if keep:
        sql += f" AND id NOT IN ({','.join('?' * len(keep))})"
        params.extend(keep)
    return int(conn.execute(sql, params).rowcount)


class SqliteDeadlineRepository:
    def upsert(self, deadline_id: str, module_id: str, schema_name: str, field_name: str, description: str,
               due_date: str, thresholds: Sequence[int], *, source_document: Optional[str] = None,
               source_page: Optional[int] = None, source_document_id: Optional[str] = None,
               tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        limits = prepare.deadline(deadline_id, module_id, schema_name, field_name, description, due_date, thresholds,
                                  source_document, source_page, source_document_id)
        with connection() as conn:
            _upsert(conn, tenant, (deadline_id, module_id, schema_name, field_name, description, due_date, limits,
                                   source_document, source_page, source_document_id))

    def sync_documents(self, deadlines: Sequence[DeadlineWrite], *,
                       expected: Mapping[str, Mapping[str, ExtractionResult]],
                       tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        seen = prepare.expected_results(expected)
        prepared = prepare.deadline_writes(deadlines, seen)
        if not seen:
            return 0
        scope = sorted(seen)
        with write_connection() as conn:
            for document_id in scope:
                require_live(conn, document_id, tenant)
                now = read_results(conn, document_id, tenant)
                if {name: prepare.snapshot(result) for name, result in now.items()} != seen[document_id]:
                    raise ResultConflict(f"the results of document {document_id!r} changed since they were read")
            for item, limits in prepared:
                _upsert(conn, tenant, _values(item, limits))
            return _deactivate_missing(conn, tenant, scope, [item.deadline_id for item, _ in prepared])

    def list_active(self, *, tenant_id: Optional[str] = None) -> List[StoredDeadline]:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            found = conn.execute(
                f"SELECT {rows.DEADLINE_COLUMNS} FROM deadlines WHERE active = 1 AND tenant_id = ? "
                "ORDER BY due_date ASC, rowid ASC", (tenant,)).fetchall()
        return [rows.to_deadline(r) for r in found]

    def deactivate_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("deactivate_for_document", "document_id", document_id)
        with connection() as conn:
            cur = conn.execute(
                "UPDATE deadlines SET active = 0 WHERE active = 1 AND source_document_id = ? AND tenant_id = ?",
                (document_id, tenant))
            return int(cur.rowcount)

    def deactivate_missing(self, keep_ids: Iterable[str], document_ids: Iterable[str], *,
                           tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        scope = prepare.scope_ids("deactivate_missing", "document_ids", document_ids)
        keep: Tuple[str, ...] = tuple(keep_ids)
        if not scope:
            return 0
        with connection() as conn:
            return _deactivate_missing(conn, tenant, scope, keep)

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            return int(conn.execute("UPDATE deadlines SET active = 0 WHERE active = 1 AND tenant_id = ?",
                                    (tenant,)).rowcount)

    def count_active_other_tenants(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            # `IS NOT` also counts legacy rows whose tenant is still NULL: they are not visible either
            return int(conn.execute("SELECT COUNT(*) FROM deadlines WHERE active = 1 AND tenant_id IS NOT ?",
                                    (tenant,)).fetchone()[0])
