"""SQLite `PrivacyRepository` (ADR 0020). One transaction per erasure, under SQLite's write lock.

The legacy `users` table has no tenant column (ADR 0007): the tenant is isolated by the rows that refer to the user, and
the `users` row is dropped only when no row of any tenant refers to it any more. `review_events` is read, counted and
never written. Counts in the ledger name tables, never values.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from app.domain.jobs import JobStatus
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection, write_connection
from app.storage.errors import ErasureBlocked, NotFound
from app.storage.protocols import Footprint, LedgerEntry
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text

USER, RECIPIENT = "user", "recipient"
_ACTIVE_JOB = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)


def _all(conn: sqlite3.Connection, columns: str, sql: str, params: Tuple[Any, ...]) -> Tuple[Dict[str, Any], ...]:
    return tuple(rows.plain(r, columns) for r in conn.execute(sql, params).fetchall())


def _count(conn: sqlite3.Connection, sql: str, params: Tuple[Any, ...]) -> int:
    return int(conn.execute(sql, params).fetchone()[0])


def _user_sections(conn: sqlite3.Connection, tenant: str, user: str) -> Dict[str, Tuple[Dict[str, Any], ...]]:
    return {
        "documents": _all(conn, rows.EXPORT_DOCUMENT_COLUMNS, f"SELECT {rows.EXPORT_DOCUMENT_COLUMNS} FROM documents "
                          "WHERE tenant_id = ? AND user_id = ? ORDER BY rowid", (tenant, user)),
        "conversations": _all(conn, rows.EXPORT_CONVERSATION_COLUMNS, f"SELECT {rows.EXPORT_CONVERSATION_COLUMNS} FROM conversations "
                              "WHERE tenant_id = ? AND user_id = ? ORDER BY rowid", (tenant, user)),
        "messages": _all(conn, rows.EXPORT_MESSAGE_COLUMNS,
                         "SELECT m.id, m.conversation_id, m.role, m.content, m.created_at FROM messages m "
                         "JOIN conversations c ON c.id = m.conversation_id AND c.tenant_id = m.tenant_id "
                         "WHERE c.tenant_id = ? AND c.user_id = ? ORDER BY m.rowid", (tenant, user)),
        "review_events": _all(conn, rows.EXPORT_EVENT_COLUMNS, f"SELECT {rows.EXPORT_EVENT_COLUMNS} FROM review_events "
                              "WHERE tenant_id = ? AND reviewer_id = ? ORDER BY rowid", (tenant, user)),
        "jobs": _all(conn, rows.EXPORT_JOB_COLUMNS, f"SELECT {rows.EXPORT_JOB_COLUMNS} FROM jobs WHERE tenant_id = ? AND requested_by = ? "
                     "ORDER BY rowid", (tenant, user)),
        "erasure_ledger": _all(conn, rows.EXPORT_LEDGER_COLUMNS, f"SELECT {rows.EXPORT_LEDGER_COLUMNS} FROM erasure_ledger "
                               "WHERE tenant_id = ? AND requested_by = ? ORDER BY rowid", (tenant, user)),
    }


def _recipient_sections(conn: sqlite3.Connection, tenant: str, channel: str,
                        address: str) -> Dict[str, Tuple[Dict[str, Any], ...]]:
    key = (tenant, channel, address)
    return {
        "alert_recipients": _all(conn, rows.EXPORT_RECIPIENT_COLUMNS, f"SELECT {rows.EXPORT_RECIPIENT_COLUMNS} FROM alert_recipients "
                                 "WHERE tenant_id = ? AND channel = ? AND address = ? ORDER BY rowid", key),
        "alert_log": _all(conn, rows.EXPORT_LOG_COLUMNS, f"SELECT {rows.EXPORT_LOG_COLUMNS} FROM alert_log "
                          "WHERE tenant_id = ? AND channel = ? AND recipient = ? ORDER BY rowid", key),
        "alert_outbox": _all(conn, rows.EXPORT_OUTBOX_COLUMNS, f"SELECT {rows.EXPORT_OUTBOX_COLUMNS} FROM alert_outbox "
                             "WHERE tenant_id = ? AND channel = ? AND recipient = ? ORDER BY rowid", key),
    }


def _append(conn: sqlite3.Connection, ledger_id: str, tenant: str, kind: str, alias: str, requested_by: str,
            erased_at: str, counts: Mapping[str, int]) -> LedgerEntry:
    conn.execute(
        f"INSERT INTO erasure_ledger ({rows.LEDGER_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (ledger_id, tenant, kind, alias, requested_by, erased_at, json.dumps(counts, sort_keys=True)))
    return rows.to_ledger_entry(conn.execute(f"SELECT {rows.LEDGER_COLUMNS} FROM erasure_ledger WHERE id = ?",
                                             (ledger_id,)).fetchone())


class SqlitePrivacyRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def user_footprint(self, user_id: str, *, tenant_id: Optional[str] = None) -> Footprint:
        tenant = resolve_tenant(tenant_id)
        require_text("user_footprint", "user_id", user_id)
        with connection() as conn:
            return Footprint(_user_sections(conn, tenant, user_id))

    def recipient_footprint(self, channel: str, address: str, *, tenant_id: Optional[str] = None) -> Footprint:
        tenant = resolve_tenant(tenant_id)
        kind, target = prepare.recipient(channel, address)
        with connection() as conn:
            return Footprint(_recipient_sections(conn, tenant, kind, target))

    def erase_user(self, user_id: str, *, alias_for: Callable[[str], str], requested_by: str,
                   tenant_id: Optional[str] = None) -> LedgerEntry:
        tenant = resolve_tenant(tenant_id)
        require_text("erase_user", "user_id", user_id)
        require_text("erase_user", "requested_by", requested_by)
        erased_at = format_timestamp(self._clock())
        with write_connection() as conn:
            sections = _user_sections(conn, tenant, user_id)
            own = {name: rows_ for name, rows_ in sections.items() if name != "erasure_ledger"}
            if not any(own.values()):
                raise NotFound("user not found")                # fixed: the subject is an identity-provider id, maybe an email
            running = _count(conn, "SELECT COUNT(*) FROM jobs WHERE tenant_id = ? AND requested_by = ? "
                             f"AND status IN ({','.join('?' * len(_ACTIVE_JOB))})", (tenant, user_id, *_ACTIVE_JOB))
            if running:
                raise ErasureBlocked("a job of the user is queued or running")
            ledger_id = str(uuid.uuid4())
            alias = require_text("erase_user", "alias", alias_for(ledger_id))
            if sections["documents"]:                  # the document keeps an owner: the alias, as a user of its own
                conn.execute("INSERT OR IGNORE INTO users (id) VALUES (?)", (alias,))
            messages = conn.execute(
                "DELETE FROM messages WHERE tenant_id = ? AND conversation_id IN "
                "(SELECT id FROM conversations WHERE tenant_id = ? AND user_id = ?)", (tenant, tenant, user_id)).rowcount
            conversations = conn.execute("DELETE FROM conversations WHERE tenant_id = ? AND user_id = ?",
                                         (tenant, user_id)).rowcount
            documents = conn.execute("UPDATE documents SET user_id = ? WHERE tenant_id = ? AND user_id = ?",
                                     (alias, tenant, user_id)).rowcount
            jobs = conn.execute("UPDATE jobs SET requested_by = ? WHERE tenant_id = ? AND requested_by = ?",
                                (alias, tenant, user_id)).rowcount
            users = conn.execute(
                "DELETE FROM users WHERE id = ? AND NOT EXISTS (SELECT 1 FROM documents WHERE user_id = ?) "
                "AND NOT EXISTS (SELECT 1 FROM conversations WHERE user_id = ?)", (user_id, user_id, user_id)).rowcount
            counts = {"conversations": conversations, "messages": messages, "documents": documents, "jobs": jobs,
                      "users": users, "retained_review_events": len(sections["review_events"])}
            return _append(conn, ledger_id, tenant, USER, alias, requested_by, erased_at, counts)

    def erase_recipient(self, channel: str, address: str, *, alias_for: Callable[[str], str], requested_by: str,
                        tenant_id: Optional[str] = None) -> LedgerEntry:
        tenant = resolve_tenant(tenant_id)
        kind, target = prepare.recipient(channel, address)
        require_text("erase_recipient", "requested_by", requested_by)
        erased_at = format_timestamp(self._clock())
        key = (tenant, kind, target)
        with write_connection() as conn:
            sections = _recipient_sections(conn, tenant, kind, target)
            if not any(sections.values()):
                raise NotFound("recipient not found")
            if _count(conn, "SELECT COUNT(*) FROM alert_outbox WHERE tenant_id = ? AND channel = ? AND recipient = ? "
                      "AND status = 'sending'", key):
                raise ErasureBlocked("an alert to the recipient is being sent")
            ledger_id = str(uuid.uuid4())
            alias = require_text("erase_recipient", "alias", alias_for(ledger_id))
            # a delivery that has not happened yet must never happen: delete it, do not keep it under the alias
            dropped = conn.execute("DELETE FROM alert_outbox WHERE tenant_id = ? AND channel = ? AND recipient = ? "
                                   "AND status IN ('pending', 'failed')", key).rowcount
            outbox = conn.execute(
                "UPDATE alert_outbox SET recipient = ?, last_error = replace(last_error, ?, ?) "
                "WHERE tenant_id = ? AND channel = ? AND recipient = ?", (alias, target, alias, *key)).rowcount
            log = conn.execute(
                "UPDATE alert_log SET recipient = ?, error = replace(error, ?, ?) "
                "WHERE tenant_id = ? AND channel = ? AND recipient = ?", (alias, target, alias, *key)).rowcount
            recipients = conn.execute("DELETE FROM alert_recipients WHERE tenant_id = ? AND channel = ? AND address = ?",
                                      key).rowcount
            counts = {"recipients": recipients, "alert_log": log, "outbox_aliased": outbox, "outbox_dropped": dropped}
            return _append(conn, ledger_id, tenant, RECIPIENT, alias, requested_by, erased_at, counts)

    def list_ledger(self, *, tenant_id: Optional[str] = None) -> List[LedgerEntry]:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            found = conn.execute(f"SELECT {rows.LEDGER_COLUMNS} FROM erasure_ledger WHERE tenant_id = ? "
                                 "ORDER BY rowid", (tenant,)).fetchall()
        return [rows.to_ledger_entry(r) for r in found]

    def erased_users(self, *, tenant_id: Optional[str] = None) -> Mapping[str, str]:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            found = conn.execute("SELECT alias, MAX(erased_at) AS erased_at FROM erasure_ledger "
                                 "WHERE tenant_id = ? AND subject_kind = 'user' GROUP BY alias", (tenant,)).fetchall()
        return {str(r["alias"]): str(r["erased_at"]) for r in found}
