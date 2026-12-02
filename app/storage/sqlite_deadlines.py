"""SQLite `DeadlineRepository`: tenant-scoped deadlines, same semantics as `app.alerts.store`."""
from __future__ import annotations

import json
from datetime import date
from typing import Any, Iterable, List, Optional, Sequence, Tuple

from app.storage.connection import connection
from app.storage.errors import DeadlineIdConflict
from app.storage.protocols import StoredDeadline
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def _iso_date(owner: str, value: object) -> str:
    """Exactly `YYYY-MM-DD` and a real calendar date (`fromisoformat` alone also accepts other shapes)."""
    if isinstance(value, str) and len(value) == 10:
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise ValueError(f"{owner}.due_date must be an ISO date YYYY-MM-DD")


def _thresholds(owner: str, value: object) -> List[int]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{owner}.thresholds must be a list of non-negative ints")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(f"{owner}.thresholds must be a list of non-negative ints")
    return list(value)


def _scope_ids(owner: str, name: str, values: object) -> List[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError(f"{owner}.{name} must be an iterable of non-empty strings")
    out = list(values)
    for item in out:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{owner}.{name} must contain only non-empty strings")
    return out


def _to_deadline(row: Any) -> StoredDeadline:
    return StoredDeadline(
        deadline_id=str(row["id"]), tenant_id=str(row["tenant_id"]), module_id=str(row["module_id"]),
        schema_name=str(row["schema_name"]), field_name=str(row["field_name"]), description=str(row["description"]),
        due_date=str(row["due_date"]), thresholds=tuple(int(t) for t in json.loads(row["thresholds"])),
        active=bool(row["active"]), created_at=str(row["created_at"]),
        source_document=None if row["source_document"] is None else str(row["source_document"]),
        source_page=None if row["source_page"] is None else int(row["source_page"]),
        source_document_id=None if row["source_document_id"] is None else str(row["source_document_id"]),
    )


class SqliteDeadlineRepository:
    def upsert(self, deadline_id: str, module_id: str, schema_name: str, field_name: str, description: str,
               due_date: str, thresholds: Sequence[int], *, source_document: Optional[str] = None,
               source_page: Optional[int] = None, source_document_id: Optional[str] = None,
               tenant_id: Optional[str] = None) -> None:
        owner = "upsert"
        tenant = resolve_tenant(tenant_id)
        require_text(owner, "deadline_id", deadline_id)
        require_text(owner, "module_id", module_id)
        require_text(owner, "schema_name", schema_name)
        require_text(owner, "field_name", field_name)
        require_text(owner, "description", description)
        _iso_date(owner, due_date)
        thr = _thresholds(owner, thresholds)
        if source_document is not None and not isinstance(source_document, str):
            raise ValueError(f"{owner}.source_document must be a str or None")
        if source_page is not None and (isinstance(source_page, bool) or not isinstance(source_page, int)):
            raise ValueError(f"{owner}.source_page must be an int or None")
        if source_document_id is not None:
            require_text(owner, "source_document_id", source_document_id)
        with connection() as conn:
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
                (deadline_id, module_id, schema_name, field_name, description, due_date, json.dumps(thr),
                 source_document, source_page, source_document_id, tenant),
            )
            owner_row = conn.execute("SELECT tenant_id FROM deadlines WHERE id = ?", (deadline_id,)).fetchone()
            if owner_row is None or owner_row["tenant_id"] != tenant:
                # the UPDATE was skipped by the tenant guard: the row belongs to someone else (or to nobody yet)
                raise DeadlineIdConflict(f"deadline id {deadline_id!r} is owned by another tenant")

    def list_active(self, *, tenant_id: Optional[str] = None) -> List[StoredDeadline]:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            rows = conn.execute(
                "SELECT * FROM deadlines WHERE active = 1 AND tenant_id = ? ORDER BY due_date ASC, rowid ASC",
                (tenant,)).fetchall()
        return [_to_deadline(r) for r in rows]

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
        scope = _scope_ids("deactivate_missing", "document_ids", document_ids)
        keep: Tuple[str, ...] = tuple(keep_ids)
        if not scope:
            return 0
        sql = (f"UPDATE deadlines SET active = 0 WHERE active = 1 AND tenant_id = ? "
               f"AND source_document_id IN ({','.join('?' * len(scope))})")
        params: List[Any] = [tenant, *scope]
        if keep:
            sql += f" AND id NOT IN ({','.join('?' * len(keep))})"
            params.extend(keep)
        with connection() as conn:
            return int(conn.execute(sql, params).rowcount)

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            return int(conn.execute("UPDATE deadlines SET active = 0 WHERE active = 1 AND tenant_id = ?",
                                    (tenant,)).rowcount)
