"""SQLite `ReviewRepository`: append-only audit trail of human edits (ISO 14001)."""
from __future__ import annotations

import json
import uuid
from typing import Any, List, Optional, Sequence, Tuple

from app.domain.models import FieldValue
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.errors import NotFound
from app.storage.protocols import ReviewEdit, ReviewEvent
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def _opt_text(owner: str, name: str, value: object) -> Optional[str]:
    return None if value is None else require_text(owner, name, value)


def _dump_value(owner: str, value: FieldValue) -> str:
    try:
        return json.dumps(value.to_dict(), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{owner} is not JSON-serialisable: {exc}") from None


def _prepare(index: int, edit: object) -> Tuple[ReviewEdit, Optional[str], str]:
    owner = f"edits[{index}]"
    if not isinstance(edit, ReviewEdit):
        raise ValueError(f"{owner} must be a ReviewEdit")
    require_text(owner, "schema_name", edit.schema_name)
    require_text(owner, "field_name", edit.field_name)
    _opt_text(owner, "module_id", edit.module_id)
    _opt_text(owner, "record_key", edit.record_key)
    _opt_text(owner, "reason", edit.reason)
    page = edit.source_page
    if page is not None and (isinstance(page, bool) or not isinstance(page, int)):
        raise ValueError(f"{owner}.source_page must be an int or None")
    if not isinstance(edit.new_value, FieldValue):
        raise ValueError(f"{owner}.new_value must be a FieldValue")
    if edit.old_value is not None and not isinstance(edit.old_value, FieldValue):
        raise ValueError(f"{owner}.old_value must be a FieldValue or None")
    if edit.old_value == edit.new_value:
        raise ValueError(f"{owner} is unchanged (old_value equals new_value): nothing to audit")
    old_json = None if edit.old_value is None else _dump_value(f"{owner}.old_value", edit.old_value)
    return edit, old_json, _dump_value(f"{owner}.new_value", edit.new_value)


def _to_event(row: Any) -> ReviewEvent:
    owner = f"review_events[{row['id']}]"
    try:
        old = None if row["old_json"] is None else FieldValue.from_dict(json.loads(row["old_json"]))
        new = FieldValue.from_dict(json.loads(row["new_json"]))
    except ValueError as exc:                   # JSONDecodeError is a ValueError too
        raise ValueError(f"{owner}: {exc}") from None
    return ReviewEvent(
        event_id=str(row["id"]), tenant_id=str(row["tenant_id"]), document_id=str(row["document_id"]),
        schema_name=str(row["schema_name"]), field_name=str(row["field_name"]), new_value=new, old_value=old,
        reviewer_id=str(row["reviewer_id"]), reviewed_at=str(row["reviewed_at"]),
        module_id=None if row["module_id"] is None else str(row["module_id"]),
        record_key=None if row["record_key"] is None else str(row["record_key"]),
        source_page=None if row["source_page"] is None else int(row["source_page"]),
        reason=None if row["reason"] is None else str(row["reason"]),
    )


class SqliteReviewRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def record_edits(self, document_id: str, edits: Sequence[ReviewEdit], *, reviewer_id: str,
                     tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        require_text("record_edits", "document_id", document_id)
        require_text("record_edits", "reviewer_id", reviewer_id)
        if isinstance(edits, (str, bytes)) or not isinstance(edits, (list, tuple)) or not edits:
            raise ValueError("edits must be a non-empty list of ReviewEdit")
        prepared = [_prepare(i, e) for i, e in enumerate(edits)]
        reviewed_at = format_timestamp(self._clock())
        rows = [(str(uuid.uuid4()), tenant, document_id, e.module_id, e.schema_name, e.record_key, e.source_page,
                 e.field_name, old_json, new_json, reviewer_id, reviewed_at, e.reason)
                for e, old_json, new_json in prepared]
        with connection() as conn:
            doc = conn.execute("SELECT removed_at FROM documents WHERE id = ? AND tenant_id = ?",
                               (document_id, tenant)).fetchone()
            if doc is None or doc["removed_at"] is not None:
                raise NotFound(f"document {document_id!r} not found")
            conn.executemany(
                "INSERT INTO review_events (id, tenant_id, document_id, module_id, schema_name, record_key, "
                "source_page, field_name, old_json, new_json, reviewer_id, reviewed_at, reason) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            stored = conn.execute(
                "SELECT * FROM review_events WHERE id IN (%s) ORDER BY rowid ASC" % ",".join("?" * len(rows)),
                [r[0] for r in rows]).fetchall()
        return [_to_event(r) for r in stored]

    def list_events(self, document_id: str, *, schema_name: Optional[str] = None,
                    record_key: Optional[str] = None, tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_events", "document_id", document_id)
        sql = "SELECT * FROM review_events WHERE document_id = ? AND tenant_id = ?"
        params: List[Any] = [document_id, tenant]
        if schema_name is not None:
            sql += " AND schema_name = ?"
            params.append(require_text("list_events", "schema_name", schema_name))
        if record_key is not None:
            sql += " AND record_key = ?"
            params.append(require_text("list_events", "record_key", record_key))
        sql += " ORDER BY reviewed_at ASC, rowid ASC"
        with connection() as conn:
            return [_to_event(r) for r in conn.execute(sql, params).fetchall()]
