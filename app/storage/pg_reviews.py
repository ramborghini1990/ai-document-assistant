"""PostgreSQL `ReviewRepository`: append-only audit trail, same contract as `sqlite_reviews.py`."""
from __future__ import annotations

import uuid
from typing import Any, List, Optional, Sequence

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.pg_connection import Connect, PgSession, connection, tenant_session
from app.storage.pg_documents import require_live
from app.storage.protocols import ReviewEdit, ReviewEvent
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def insert_events(db: PgSession, tenant: str, document_id: str, prepared: Sequence[prepare.EditRow],
                  reviewer_id: str, reviewed_at: str) -> List[ReviewEvent]:
    """Append prepared audit entries inside the caller's transaction, which has checked that the document is live."""
    values = [(str(uuid.uuid4()), tenant, document_id, e.module_id, e.schema_name, e.record_key, e.source_page,
               e.field_name, old_json, new_json, reviewer_id, reviewed_at, e.reason)
              for e, old_json, new_json in prepared]
    db.executemany(
        f"INSERT INTO review_events ({rows.REVIEW_COLUMNS}) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)", values)
    stored = db.execute(
        f"SELECT {rows.REVIEW_COLUMNS} FROM review_events WHERE id = ANY(%s::text[]) ORDER BY seq ASC",
        ([v[0] for v in values],)).fetchall()
    return [rows.to_event(r) for r in stored]


class PostgresReviewRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def record_edits(self, document_id: str, edits: Sequence[ReviewEdit], *, reviewer_id: str,
                     tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        require_text("record_edits", "document_id", document_id)
        require_text("record_edits", "reviewer_id", reviewer_id)
        prepared = prepare.review_edits(edits)
        reviewed_at = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            require_live(db, document_id, tenant)
            return insert_events(db, tenant, document_id, prepared, reviewer_id, reviewed_at)

    def list_events(self, document_id: str, *, schema_name: Optional[str] = None,
                    record_key: Optional[str] = None, tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_events", "document_id", document_id)
        sql = f"SELECT {rows.REVIEW_COLUMNS} FROM review_events WHERE document_id = %s AND tenant_id = %s"
        params: List[Any] = [document_id, tenant]
        if schema_name is not None:
            sql += " AND schema_name = %s"
            params.append(require_text("list_events", "schema_name", schema_name))
        if record_key is not None:
            sql += " AND record_key = %s"
            params.append(require_text("list_events", "record_key", record_key))
        sql += " ORDER BY reviewed_at ASC, seq ASC"
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(sql, params).fetchall()
        return [rows.to_event(r) for r in found]
