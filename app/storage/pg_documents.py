"""PostgreSQL `DocumentRepository`: same contract as `sqlite_documents.py`.

Writers that depend on the document being live lock its row first, so a concurrent removal cannot slip between the
check and the write.
"""
from __future__ import annotations

import uuid
from typing import Any, List, Mapping, Optional, Sequence, Tuple

from app.domain.privacy import REDACTED_DESCRIPTION
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import DocumentIdConflict, NotFound
from app.storage.pg_connection import Connect, PgSession, connection, tenant_session
from app.storage.protocols import StoredDocument
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def require_live(db: PgSession, document_id: str, tenant: str) -> None:
    """Lock the document row for this transaction; `NotFound` when unknown, removed or of another tenant."""
    doc = db.execute("SELECT removed_at FROM documents WHERE id = %s AND tenant_id = %s FOR UPDATE",
                     (document_id, tenant)).fetchone()
    if doc is None or doc["removed_at"] is not None:
        raise NotFound(f"document {document_id!r} not found")


class PostgresDocumentRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def add(self, user_id: str, filename: str, *, document_id: Optional[str] = None,
            tenant_id: Optional[str] = None) -> StoredDocument:
        tenant = resolve_tenant(tenant_id)
        require_text("add", "user_id", user_id)
        require_text("add", "filename", filename)
        doc_id = str(uuid.uuid4()) if document_id is None else require_text("add", "document_id", document_id)
        uploaded_at = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            # KEY SHARE: an erasure of this user (ADR 0020) holds the row, so this waits and then finds no user: `NotFound`,
            # not a foreign key error at the insert
            if db.execute("SELECT 1 AS found FROM users WHERE tenant_id = %s AND id = %s FOR KEY SHARE",
                          (tenant, user_id)).fetchone() is None:
                raise NotFound(f"user {user_id!r} does not exist")
            row = db.execute(
                "INSERT INTO documents (id, tenant_id, user_id, filename, uploaded_at) VALUES (%s, %s, %s, %s, %s) "
                f"ON CONFLICT (id) DO NOTHING RETURNING {rows.DOCUMENT_COLUMNS}",
                (doc_id, tenant, user_id, filename, uploaded_at)).fetchone()
            if row is None:
                raise DocumentIdConflict(f"document id {doc_id!r} is already taken")
        return rows.to_document(row)

    def get(self, document_id: str, *, tenant_id: Optional[str] = None,
            include_removed: bool = False) -> Optional[StoredDocument]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "document_id", document_id)
        sql = f"SELECT {rows.DOCUMENT_COLUMNS} FROM documents WHERE id = %s AND tenant_id = %s"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(sql, (document_id, tenant)).fetchone()
        return None if row is None else rows.to_document(row)

    def list_documents(self, *, tenant_id: Optional[str] = None,
                       include_removed: bool = False) -> List[StoredDocument]:
        tenant = resolve_tenant(tenant_id)
        sql = f"SELECT {rows.DOCUMENT_COLUMNS} FROM documents WHERE tenant_id = %s"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        sql += " ORDER BY uploaded_at ASC, seq ASC"
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(sql, (tenant,)).fetchall()
        return [rows.to_document(r) for r in found]

    def mark_removed(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_removed", "document_id", document_id)
        now = format_timestamp(self._clock())
        scope = (document_id, tenant)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute("SELECT removed_at FROM documents WHERE id = %s AND tenant_id = %s FOR UPDATE",
                             scope).fetchone()
            if row is None:
                raise NotFound(f"document {document_id!r} not found")
            if row["removed_at"] is None:
                db.execute("UPDATE documents SET removed_at = %s WHERE id = %s AND tenant_id = %s", (now, *scope))
            # same transaction as the soft delete; review_events are deliberately left alone (audit trail)
            db.execute("UPDATE deadlines SET active = FALSE WHERE active AND source_document_id = %s "
                       "AND tenant_id = %s", scope)
            # the description was built from field values (a person's name, ADR 0020); the id and the alert history stay
            db.execute("UPDATE deadlines SET description = %s WHERE source_document_id = %s AND tenant_id = %s",
                       (REDACTED_DESCRIPTION, *scope))
            db.execute("DELETE FROM document_pages WHERE document_id = %s AND tenant_id = %s", scope)
            db.execute("DELETE FROM document_chunks WHERE document_id = %s AND tenant_id = %s", scope)
            db.execute("DELETE FROM extraction_records WHERE document_id = %s AND tenant_id = %s", scope)
            db.execute("DELETE FROM extraction_results WHERE document_id = %s AND tenant_id = %s", scope)

    def save_pages(self, document_id: str, pages: Sequence[Mapping[str, Any]], *,
                   tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("save_pages", "document_id", document_id)
        values = [(tenant, document_id, index, number, text.encode("utf-8"), extra)
                  for index, number, text, extra in prepare.pages(pages)]
        with tenant_session(self._connect, tenant) as db:
            require_live(db, document_id, tenant)
            db.execute("DELETE FROM document_pages WHERE document_id = %s AND tenant_id = %s", (document_id, tenant))
            db.executemany(
                "INSERT INTO document_pages (tenant_id, document_id, page_index, page_number, text_utf8, extra_json) "
                "VALUES (%s, %s, %s, %s, %s, %s)", values)

    def get_pages(self, document_id: str, *, tenant_id: Optional[str] = None) -> Tuple[Mapping[str, Any], ...]:
        tenant = resolve_tenant(tenant_id)
        require_text("get_pages", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                "SELECT page_number, text_utf8, extra_json FROM document_pages "
                "WHERE document_id = %s AND tenant_id = %s ORDER BY page_index ASC", (document_id, tenant)).fetchall()
        return tuple(rows.to_page(r["page_number"], bytes(r["text_utf8"]).decode("utf-8"), r["extra_json"])
                     for r in found)
