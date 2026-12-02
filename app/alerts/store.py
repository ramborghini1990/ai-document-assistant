import logging
import sqlite3
import json
from contextlib import contextmanager
from app.config import get_db_path
from typing import Any, Dict, Iterable, Iterator, List, Optional

logger = logging.getLogger(__name__)


@contextmanager
def get_connection() -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(get_db_path(), timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def ensure_alert_tables() -> None:
    """ایجاد جداول مورد نیاز برای سیستم هشدارها در صورت عدم وجود."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.executescript("""
        CREATE TABLE IF NOT EXISTS deadlines (
          id TEXT PRIMARY KEY,
          module_id TEXT NOT NULL,
          schema_name TEXT NOT NULL,
          field_name TEXT NOT NULL,
          description TEXT NOT NULL,
          due_date TEXT NOT NULL,
          thresholds TEXT NOT NULL,
          source_document TEXT,
          source_page INTEGER,
          active INTEGER NOT NULL DEFAULT 1,
          created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
          source_document_id TEXT
        );

        CREATE TABLE IF NOT EXISTS alert_recipients (
          id TEXT PRIMARY KEY,
          channel TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
          address TEXT NOT NULL,
          active INTEGER NOT NULL DEFAULT 1,
          UNIQUE(channel, address)
        );

        CREATE TABLE IF NOT EXISTS alert_log (
          id TEXT PRIMARY KEY,
          deadline_id TEXT NOT NULL,
          due_date TEXT NOT NULL,
          threshold_days INTEGER NOT NULL,
          channel TEXT NOT NULL,
          recipient TEXT NOT NULL,
          status TEXT NOT NULL,
          error TEXT,
          sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );

        CREATE UNIQUE INDEX IF NOT EXISTS ux_alert_sent
          ON alert_log(deadline_id, due_date, threshold_days, channel, recipient) WHERE status = 'sent';
        """)
        # additive migration: tables created before Prep Step 3 have no `source_document_id` (stays NULL there)
        cols = {row["name"] for row in cursor.execute("PRAGMA table_info(deadlines)").fetchall()}
        if "source_document_id" not in cols:
            cursor.execute("ALTER TABLE deadlines ADD COLUMN source_document_id TEXT")
        cursor.execute("CREATE INDEX IF NOT EXISTS ix_deadlines_source_document_id ON deadlines(source_document_id)")
        conn.commit()


def upsert_deadline(
    deadline_id: str,
    module_id: str,
    schema_name: str,
    field_name: str,
    description: str,
    due_date: str,
    thresholds: List[int],
    source_document: Optional[str] = None,
    source_page: Optional[int] = None,
    source_document_id: Optional[str] = None
) -> None:
    """Insert or update a deadline, keeping its unique id.

    `source_document_id` (optional) is the identity of the upload the deadline comes from; `source_document`
    is the display name only. Rows written without it stay NULL: the name is never used to guess one.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO deadlines (
            id, module_id, schema_name, field_name, description, due_date, thresholds, source_document, source_page,
            source_document_id, active
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(id) DO UPDATE SET
            due_date = excluded.due_date,
            description = excluded.description,
            thresholds = excluded.thresholds,
            active = 1;
        """, (
            deadline_id, module_id, schema_name, field_name, description,
            due_date, json.dumps(thresholds), source_document, source_page, source_document_id
        ))
        conn.commit()


def get_active_deadlines() -> List[Dict[str, Any]]:
    """دریافت کلیه سررسیدهای فعال."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM deadlines WHERE active = 1 ORDER BY due_date ASC")
        return [dict(row) for row in cursor.fetchall()]


def add_recipient(recipient_id: str, channel: str, address: str) -> bool:
    """ثبت گیرنده جدید هشدار (ایمیل یا پیامک)."""
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            INSERT INTO alert_recipients (id, channel, address, active)
            VALUES (?, ?, ?, 1)
            ON CONFLICT(channel, address) DO UPDATE SET active = 1;
            """, (recipient_id, channel, address))
            conn.commit()
            return True
    except Exception:
        logger.exception("add_recipient_failed channel=%s", channel)
        return False


def get_active_recipients(channel: Optional[str] = None) -> List[Dict[str, Any]]:
    """دریافت فهرست گیرندگان فعال."""
    with get_connection() as conn:
        cursor = conn.cursor()
        if channel:
            cursor.execute("SELECT * FROM alert_recipients WHERE active = 1 AND channel = ?", (channel,))
        else:
            cursor.execute("SELECT * FROM alert_recipients WHERE active = 1")
        return [dict(row) for row in cursor.fetchall()]


def is_alert_already_sent(deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str) -> bool:
    """بررسی ارسال قبلی هشدار جهت جلوگیری از تکرار."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        SELECT 1 FROM alert_log
        WHERE deadline_id = ? AND due_date = ? AND threshold_days = ? AND channel = ? AND recipient = ? AND status = 'sent'
        """, (deadline_id, due_date, threshold_days, channel, recipient))
        return cursor.fetchone() is not None


def log_alert_result(
    log_id: str,
    deadline_id: str,
    due_date: str,
    threshold_days: int,
    channel: str,
    recipient: str,
    status: str,
    error: Optional[str] = None
) -> None:
    """ثبت نتیجه ارسال در لاگ."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO alert_log (id, deadline_id, due_date, threshold_days, channel, recipient, status, error)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (log_id, deadline_id, due_date, threshold_days, channel, recipient, status, error))
        conn.commit()

def deactivate_deadlines_for_document(source_document: Optional[str] = None, *, document_id: Optional[str] = None) -> int:
    """Deactivate every active deadline of a removed document.

    With `document_id` only the rows of that upload are touched: a same-named file from another upload, and
    legacy rows without an id, stay active. Without it the legacy by-name match runs. One of the two is required.
    """
    if document_id is not None:
        if not document_id.strip():
            raise ValueError("deactivate_deadlines_for_document needs a non-empty source_document or document_id")
        where, param = "source_document_id = ?", document_id
    elif source_document is not None and source_document.strip():
        where, param = "source_document = ?", source_document
    else:
        raise ValueError("deactivate_deadlines_for_document needs a non-empty source_document or document_id")
    with get_connection() as conn:
        cur = conn.execute(f"UPDATE deadlines SET active = 0 WHERE active = 1 AND {where}", (param,))
        conn.commit()
        return cur.rowcount


def deactivate_missing_deadlines(
    keep_ids: Iterable[str],
    source_documents: Iterable[str],
    *,
    document_ids: Optional[Iterable[str]] = None,
) -> int:
    """Deactivate the deadlines of the given documents that are no longer produced (changed or removed).

    With `document_ids` the scope is those uploads only (`source_documents` is ignored); an empty collection
    deactivates nothing and never falls back to names. Without it the legacy by-name scope applies.
    """
    keep = list(keep_ids)
    if document_ids is not None:
        scope, column = list(document_ids), "source_document_id"
    else:
        scope, column = list(source_documents), "source_document"
    if not scope:
        return 0
    q_scope = ",".join("?" * len(scope))
    sql = f"UPDATE deadlines SET active = 0 WHERE active = 1 AND {column} IN ({q_scope})"
    params = scope
    if keep:
        sql += f" AND id NOT IN ({','.join('?' * len(keep))})"
        params = scope + keep
    with get_connection() as conn:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.rowcount


def deactivate_all_deadlines() -> int:
    """Soft-delete every active deadline (active = 0). alert_log is left intact for audit."""
    with get_connection() as conn:
        cur = conn.execute("UPDATE deadlines SET active = 0 WHERE active = 1")
        conn.commit()
        return cur.rowcount



def deactivate_recipient_by_id(recipient_id: str) -> bool:
    """Soft-delete a single alert recipient (active = 0). Returns True if a row was deactivated."""
    with get_connection() as conn:
        cur = conn.execute(
            "UPDATE alert_recipients SET active = 0 WHERE id = ? AND active = 1", (recipient_id,)
        )
        conn.commit()
        return cur.rowcount > 0


def deactivate_recipient(address: str, channel: Optional[str] = None) -> bool:
    """Soft-delete an alert recipient by address and optionally channel. Returns True if a row was deactivated."""
    with get_connection() as conn:
        if channel:
            cur = conn.execute(
                "UPDATE alert_recipients SET active = 0 WHERE address = ? AND channel = ? AND active = 1",
                (address, channel),
            )
        else:
            cur = conn.execute(
                "UPDATE alert_recipients SET active = 0 WHERE address = ? AND active = 1",
                (address,),
            )
        conn.commit()
        return cur.rowcount > 0


def deactivate_all_recipients() -> int:
    """Soft-delete every active alert recipient. Returns the number of deactivated rows."""
    with get_connection() as conn:
        cur = conn.execute("UPDATE alert_recipients SET active = 0 WHERE active = 1")
        conn.commit()
        return cur.rowcount