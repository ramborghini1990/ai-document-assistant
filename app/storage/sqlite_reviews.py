"""SQLite `ReviewRepository`: append-only audit trail of human edits (ISO 14001)."""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any, List, Optional, Sequence

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection, write_connection
from app.storage.protocols import ReviewEdit, ReviewEvent
from app.storage.sqlite_documents import require_live
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def insert_events(conn: sqlite3.Connection, tenant: str, document_id: str, prepared: Sequence[prepare.EditRow],
                  reviewer_id: str, reviewed_at: str) -> List[ReviewEvent]:
    """Append prepared audit entries inside the caller's transaction, which has checked that the document is live."""
    values = [(str(uuid.uuid4()), tenant, document_id, e.module_id, e.schema_name, e.record_key, e.source_page,
               e.field_name, old_json, new_json, reviewer_id, reviewed_at, e.reason)
              for e, old_json, new_json in prepared]
    conn.executemany(
        f"INSERT INTO review_events ({rows.REVIEW_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        values)
    stored = conn.execute(
        f"SELECT {rows.REVIEW_COLUMNS} FROM review_events WHERE id IN ({','.join('?' * len(values))}) "
        "ORDER BY rowid ASC", [v[0] for v in values]).fetchall()
    return [rows.to_event(r) for r in stored]


class SqliteReviewRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def record_edits(self, document_id: str, edits: Sequence[ReviewEdit], *, reviewer_id: str,
                     tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        require_text("record_edits", "document_id", document_id)
        require_text("record_edits", "reviewer_id", reviewer_id)
        prepared = prepare.review_edits(edits)
        reviewed_at = format_timestamp(self._clock())
        with write_connection() as conn:
            require_live(conn, document_id, tenant)
            return insert_events(conn, tenant, document_id, prepared, reviewer_id, reviewed_at)

    def list_events(self, document_id: str, *, schema_name: Optional[str] = None,
                    record_key: Optional[str] = None, tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_events", "document_id", document_id)
        sql = f"SELECT {rows.REVIEW_COLUMNS} FROM review_events WHERE document_id = ? AND tenant_id = ?"
        params: List[Any] = [document_id, tenant]
        if schema_name is not None:
            sql += " AND schema_name = ?"
            params.append(require_text("list_events", "schema_name", schema_name))
        if record_key is not None:
            sql += " AND record_key = ?"
            params.append(require_text("list_events", "record_key", record_key))
        sql += " ORDER BY reviewed_at ASC, rowid ASC"
        with connection() as conn:
            return [rows.to_event(r) for r in conn.execute(sql, params).fetchall()]
