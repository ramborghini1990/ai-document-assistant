"""SQLite `ExtractionRepository`: one `ExtractionResult` per (tenant, document, schema), stored as given."""
from __future__ import annotations

import sqlite3
from typing import Dict, List, Optional, Sequence

from app.domain.models import ExtractionResult
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection, write_connection
from app.storage.errors import ResultConflict
from app.storage.protocols import ResultWrite, ReviewEvent
from app.storage.sqlite_documents import require_live
from app.storage.sqlite_reviews import insert_events
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def read_result(conn: sqlite3.Connection, document_id: str, schema: str, tenant: str) -> Optional[ExtractionResult]:
    scope = (document_id, schema, tenant)
    head = conn.execute(
        "SELECT module_id, errors_json, processed_json FROM extraction_results "
        "WHERE document_id = ? AND schema_name = ? AND tenant_id = ?", scope).fetchone()
    if head is None:
        return None
    found = conn.execute(
        "SELECT id, record_json FROM extraction_records "
        "WHERE document_id = ? AND schema_name = ? AND tenant_id = ? ORDER BY position ASC", scope).fetchall()
    return rows.to_result(document_id, schema, head, found)


def _schemas(conn: sqlite3.Connection, document_id: str, tenant: str) -> List[str]:
    return [str(r["schema_name"]) for r in conn.execute(
        "SELECT schema_name FROM extraction_results WHERE document_id = ? AND tenant_id = ? "
        "ORDER BY schema_name ASC", (document_id, tenant))]


def read_results(conn: sqlite3.Connection, document_id: str, tenant: str) -> Dict[str, ExtractionResult]:
    """Every stored result of the document, by schema, inside the caller's transaction."""
    found = {schema: read_result(conn, document_id, schema, tenant) for schema in _schemas(conn, document_id, tenant)}
    return {schema: stored for schema, stored in found.items() if stored is not None}


def _write_result(conn: sqlite3.Connection, tenant: str, prepared: prepare.PreparedResult, saved_at: str) -> None:
    """Replace one (document, schema); the caller holds the write lock and checked the document."""
    scope = (prepared.document_id, prepared.schema, tenant)
    conn.execute("DELETE FROM extraction_records WHERE document_id = ? AND schema_name = ? AND tenant_id = ?",
                 scope)
    conn.execute("DELETE FROM extraction_results WHERE document_id = ? AND schema_name = ? AND tenant_id = ?",
                 scope)
    conn.execute(
        "INSERT INTO extraction_results (tenant_id, document_id, schema_name, module_id, errors_json, "
        "processed_json, saved_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (tenant, prepared.document_id, prepared.schema, prepared.module_id, prepared.errors, prepared.processed,
         saved_at),
    )
    conn.executemany(
        "INSERT INTO extraction_records (id, tenant_id, document_id, schema_name, position, record_key, "
        "source_page, record_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [(rid, tenant, prepared.document_id, prepared.schema, pos, key, page, payload)
         for rid, pos, key, page, payload in prepared.records],
    )


class SqliteExtractionRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def save_result(self, document_id: str, result: ExtractionResult, *,
                    tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        prepared = prepare.extraction_result("save_result", document_id, result)
        saved_at = format_timestamp(self._clock())
        with write_connection() as conn:
            require_live(conn, document_id, tenant)
            _write_result(conn, tenant, prepared, saved_at)

    def replace_results(self, writes: Sequence[ResultWrite], *, reviewer_id: str = "",
                        tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        prepared = prepare.result_writes(writes, reviewer_id)
        stamp = format_timestamp(self._clock())
        events: List[ReviewEvent] = []
        with write_connection() as conn:
            for write in prepared:                       # every check first: a conflict writes nothing at all
                require_live(conn, write.result.document_id, tenant)
                stored = read_result(conn, write.result.document_id, write.result.schema, tenant)
                if prepare.snapshot(stored) != write.expected:
                    raise ResultConflict(f"the {write.result.schema!r} result of document "
                                         f"{write.result.document_id!r} changed since it was read")
            for write in prepared:
                if write.edits:
                    events += insert_events(conn, tenant, write.result.document_id, write.edits, reviewer_id, stamp)
                _write_result(conn, tenant, write.result, stamp)
        return events

    def load_result(self, document_id: str, schema: str, *,
                    tenant_id: Optional[str] = None) -> Optional[ExtractionResult]:
        tenant = resolve_tenant(tenant_id)
        require_text("load_result", "document_id", document_id)
        require_text("load_result", "schema", schema)
        with connection() as conn:
            return read_result(conn, document_id, schema, tenant)

    def list_schemas(self, document_id: str, *, tenant_id: Optional[str] = None) -> List[str]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_schemas", "document_id", document_id)
        with connection() as conn:
            return _schemas(conn, document_id, tenant)

    def delete_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("delete_for_document", "document_id", document_id)
        with connection() as conn:
            conn.execute("DELETE FROM extraction_records WHERE document_id = ? AND tenant_id = ?", (document_id, tenant))
            cur = conn.execute("DELETE FROM extraction_results WHERE document_id = ? AND tenant_id = ?",
                               (document_id, tenant))
            return int(cur.rowcount)
