"""SQLite `DocumentRepository`: document identity, soft delete and persisted page text."""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from app.domain.privacy import REDACTED_DESCRIPTION
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection, write_connection
from app.storage.errors import DocumentIdConflict, NotFound
from app.storage.protocols import StoredDocument
from app.storage.schema import LEGACY_PAGES_TABLE
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def require_live(conn: sqlite3.Connection, document_id: str, tenant: str) -> None:
    """`NotFound` when the document is unknown, removed or of another tenant. Call inside `write_connection()`."""
    doc = conn.execute("SELECT removed_at FROM documents WHERE id = ? AND tenant_id = ?",
                       (document_id, tenant)).fetchone()
    if doc is None or doc["removed_at"] is not None:
        raise NotFound(f"document {document_id!r} not found")


class SqliteDocumentRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def add(self, user_id: str, filename: str, *, document_id: Optional[str] = None,
            tenant_id: Optional[str] = None) -> StoredDocument:
        tenant = resolve_tenant(tenant_id)
        require_text("add", "user_id", user_id)
        require_text("add", "filename", filename)
        doc_id = str(uuid.uuid4()) if document_id is None else require_text("add", "document_id", document_id)
        uploaded_at = format_timestamp(self._clock())     # same UTC clock as every other audit timestamp
        with connection() as conn:
            if conn.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
                raise NotFound(f"user {user_id!r} does not exist")
            if conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone() is not None:
                raise DocumentIdConflict(f"document id {doc_id!r} is already taken")
            try:
                conn.execute(
                    "INSERT INTO documents (id, user_id, filename, tenant_id, uploaded_at) VALUES (?, ?, ?, ?, ?)",
                    (doc_id, user_id, filename, tenant, uploaded_at),
                )
            except sqlite3.IntegrityError as exc:       # a concurrent writer took the id between check and insert
                raise DocumentIdConflict(f"document id {doc_id!r} is already taken") from exc
            row = conn.execute(f"SELECT {rows.DOCUMENT_COLUMNS} FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return rows.to_document(row)

    def get(self, document_id: str, *, tenant_id: Optional[str] = None,
            include_removed: bool = False) -> Optional[StoredDocument]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "document_id", document_id)
        sql = f"SELECT {rows.DOCUMENT_COLUMNS} FROM documents WHERE id = ? AND tenant_id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        with connection() as conn:
            row = conn.execute(sql, (document_id, tenant)).fetchone()
        return None if row is None else rows.to_document(row)

    def list_documents(self, *, tenant_id: Optional[str] = None,
                       include_removed: bool = False) -> List[StoredDocument]:
        tenant = resolve_tenant(tenant_id)
        sql = f"SELECT {rows.DOCUMENT_COLUMNS} FROM documents WHERE tenant_id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        sql += " ORDER BY uploaded_at ASC, rowid ASC"
        with connection() as conn:
            return [rows.to_document(r) for r in conn.execute(sql, (tenant,))]

    def mark_removed(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_removed", "document_id", document_id)
        now = format_timestamp(self._clock())
        with write_connection() as conn:
            row = conn.execute("SELECT removed_at FROM documents WHERE id = ? AND tenant_id = ?",
                               (document_id, tenant)).fetchone()
            if row is None:
                raise NotFound(f"document {document_id!r} not found")
            if row["removed_at"] is None:
                conn.execute("UPDATE documents SET removed_at = ? WHERE id = ? AND tenant_id = ?",
                             (now, document_id, tenant))
            # same transaction as the soft delete; review_events are deliberately left alone (audit trail)
            conn.execute("UPDATE deadlines SET active = 0 WHERE active = 1 AND source_document_id = ? "
                         "AND tenant_id = ?", (document_id, tenant))
            # the description was built from field values (a person's name, ADR 0020); the id and the alert history stay
            conn.execute("UPDATE deadlines SET description = ? WHERE source_document_id = ? AND tenant_id = ?",
                         (REDACTED_DESCRIPTION, document_id, tenant))
            conn.execute("DELETE FROM document_pages WHERE document_id = ? AND tenant_id = ?", (document_id, tenant))
            # the copy kept by the page-table upgrade has no tenant column: ownership was checked above
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
                            (LEGACY_PAGES_TABLE,)).fetchone() is not None:
                conn.execute(f"DELETE FROM {LEGACY_PAGES_TABLE} WHERE document_id = ?", (document_id,))
            conn.execute("DELETE FROM extraction_records WHERE document_id = ? AND tenant_id = ?",
                         (document_id, tenant))
            conn.execute("DELETE FROM extraction_results WHERE document_id = ? AND tenant_id = ?",
                         (document_id, tenant))

    def save_pages(self, document_id: str, pages: Sequence[Mapping[str, Any]], *,
                   tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("save_pages", "document_id", document_id)
        prepared = prepare.pages(pages)
        with write_connection() as conn:
            require_live(conn, document_id, tenant)
            conn.execute("DELETE FROM document_pages WHERE document_id = ? AND tenant_id = ?", (document_id, tenant))
            conn.executemany(
                "INSERT INTO document_pages (tenant_id, document_id, page_index, page_number, text, extra_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(tenant, document_id, index, number, text, extra) for index, number, text, extra in prepared],
            )

    def get_pages(self, document_id: str, *, tenant_id: Optional[str] = None) -> Tuple[Mapping[str, Any], ...]:
        tenant = resolve_tenant(tenant_id)
        require_text("get_pages", "document_id", document_id)
        with connection() as conn:
            found = conn.execute(
                "SELECT page_number, text, extra_json FROM document_pages "
                "WHERE document_id = ? AND tenant_id = ? ORDER BY page_index ASC",
                (document_id, tenant),
            ).fetchall()
        return tuple(rows.to_page(r["page_number"], str(r["text"]), r["extra_json"]) for r in found)
