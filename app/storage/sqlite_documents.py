"""SQLite `DocumentRepository`: document identity, soft delete and persisted page text."""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.errors import DocumentIdConflict, NotFound
from app.storage.protocols import StoredDocument
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text

_PAGE_KEYS = ("page_number", "text")
_DOC_COLUMNS = "id, tenant_id, user_id, filename, uploaded_at, removed_at"


def _to_document(row: sqlite3.Row) -> StoredDocument:
    removed = row["removed_at"]
    return StoredDocument(
        document_id=str(row["id"]), tenant_id=str(row["tenant_id"]), user_id=str(row["user_id"]),
        filename=str(row["filename"]), uploaded_at=str(row["uploaded_at"]),
        removed_at=None if removed is None else str(removed),
    )


def _prepare_pages(pages: object) -> List[Tuple[int, int, str, str]]:
    """Validate the whole input first; returns (page_index, page_number, text, extra_json) rows."""
    if isinstance(pages, (str, bytes)) or not isinstance(pages, (list, tuple)) or not pages:
        raise ValueError("pages must be a non-empty list of page mappings")
    rows: List[Tuple[int, int, str, str]] = []
    seen: set[int] = set()
    for index, page in enumerate(pages):
        if not isinstance(page, Mapping) or not all(isinstance(k, str) for k in page):
            raise ValueError(f"pages[{index}] must be a mapping with str keys")
        text = page.get("text")
        if not isinstance(text, str):
            raise ValueError(f"pages[{index}].text must be a str")
        number = page.get("page_number")
        if isinstance(number, bool) or not isinstance(number, int):
            raise ValueError(f"pages[{index}].page_number must be an int")
        if number in seen:
            raise ValueError(f"pages[{index}].page_number {number} is a duplicate")
        seen.add(number)
        extra: Dict[str, Any] = {k: v for k, v in page.items() if k not in _PAGE_KEYS}
        for key, value in extra.items():
            try:
                json.dumps(value, allow_nan=False)
            except (TypeError, ValueError):
                raise ValueError(f"pages[{index}].{key} is not JSON-serialisable") from None
        rows.append((index, number, text, json.dumps(extra, allow_nan=False)))
    return rows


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
            row = conn.execute(f"SELECT {_DOC_COLUMNS} FROM documents WHERE id = ?", (doc_id,)).fetchone()
        return _to_document(row)

    def get(self, document_id: str, *, tenant_id: Optional[str] = None,
            include_removed: bool = False) -> Optional[StoredDocument]:
        tenant = resolve_tenant(tenant_id)
        require_text("get", "document_id", document_id)
        sql = f"SELECT {_DOC_COLUMNS} FROM documents WHERE id = ? AND tenant_id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        with connection() as conn:
            row = conn.execute(sql, (document_id, tenant)).fetchone()
        return None if row is None else _to_document(row)

    def list_documents(self, *, tenant_id: Optional[str] = None,
                       include_removed: bool = False) -> List[StoredDocument]:
        tenant = resolve_tenant(tenant_id)
        sql = f"SELECT {_DOC_COLUMNS} FROM documents WHERE tenant_id = ?"
        if not include_removed:
            sql += " AND removed_at IS NULL"
        sql += " ORDER BY uploaded_at ASC, rowid ASC"
        with connection() as conn:
            return [_to_document(r) for r in conn.execute(sql, (tenant,))]

    def mark_removed(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("mark_removed", "document_id", document_id)
        now = format_timestamp(self._clock())
        with connection() as conn:
            row = conn.execute("SELECT removed_at FROM documents WHERE id = ? AND tenant_id = ?",
                               (document_id, tenant)).fetchone()
            if row is None:
                raise NotFound(f"document {document_id!r} not found")
            if row["removed_at"] is None:
                conn.execute("UPDATE documents SET removed_at = ? WHERE id = ? AND tenant_id = ?",
                             (now, document_id, tenant))
            # same transaction as the soft delete; review_events are deliberately left alone (audit trail)
            conn.execute("DELETE FROM document_pages WHERE document_id = ? AND tenant_id = ?", (document_id, tenant))
            conn.execute("DELETE FROM extraction_records WHERE document_id = ? AND tenant_id = ?",
                         (document_id, tenant))
            conn.execute("DELETE FROM extraction_results WHERE document_id = ? AND tenant_id = ?",
                         (document_id, tenant))

    def save_pages(self, document_id: str, pages: Sequence[Mapping[str, Any]], *,
                   tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("save_pages", "document_id", document_id)
        rows = _prepare_pages(pages)
        with connection() as conn:
            doc = conn.execute("SELECT removed_at FROM documents WHERE id = ? AND tenant_id = ?",
                               (document_id, tenant)).fetchone()
            if doc is None or doc["removed_at"] is not None:
                raise NotFound(f"document {document_id!r} not found")
            conn.execute("DELETE FROM document_pages WHERE document_id = ? AND tenant_id = ?", (document_id, tenant))
            conn.executemany(
                "INSERT INTO document_pages (tenant_id, document_id, page_index, page_number, text, extra_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(tenant, document_id, index, number, text, extra) for index, number, text, extra in rows],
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
        out: List[Mapping[str, Any]] = []
        for row in found:
            page: Dict[str, Any] = json.loads(row["extra_json"])
            page["page_number"] = int(row["page_number"])
            page["text"] = str(row["text"])
            out.append(page)
        return tuple(out)
