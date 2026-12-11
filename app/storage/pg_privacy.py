"""PostgreSQL `PrivacyRepository`: same contract as `sqlite_privacy.py` (ADR 0020).

One transaction per erasure inside `tenant_session`: the policies hide every other tenant, and the statements filter on the
tenant as well. The user's documents are locked first, in id order (ADR 0011), then the dependent rows. `review_events`
is read and counted, never written (its triggers would refuse it). Message content is `BYTEA`: it is decoded here.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from app.domain.jobs import JobStatus
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import ErasureBlocked, NotFound
from app.storage.pg_connection import Connect, PgSession, connection, tenant_session
from app.storage.pg_locks import lock_user
from app.storage.protocols import Footprint, LedgerEntry
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text

USER, RECIPIENT = "user", "recipient"
_ACTIVE_JOB = [JobStatus.QUEUED.value, JobStatus.RUNNING.value]


def _all(db: PgSession, columns: str, sql: str, params: Tuple[Any, ...]) -> Tuple[Dict[str, Any], ...]:
    return tuple(rows.plain(r, columns) for r in db.execute(sql, params).fetchall())


def _count(db: PgSession, sql: str, params: Tuple[Any, ...]) -> int:
    row = db.execute(sql, params).fetchone()
    assert row is not None                                   # an aggregate always returns a row
    return int(row["n"])


def _messages(db: PgSession, tenant: str, user: str) -> Tuple[Dict[str, Any], ...]:
    found = db.execute(
        "SELECT m.id, m.conversation_id, m.role, m.content_utf8, m.created_at FROM messages m "
        "JOIN conversations c ON c.id = m.conversation_id AND c.tenant_id = m.tenant_id "
        "WHERE c.tenant_id = %s AND c.user_id = %s ORDER BY m.seq", (tenant, user)).fetchall()
    return tuple(rows.plain(r, rows.EXPORT_MESSAGE_COLUMNS, content=bytes(r["content_utf8"]).decode("utf-8")) for r in found)


def _user_sections(db: PgSession, tenant: str, user: str) -> Dict[str, Tuple[Dict[str, Any], ...]]:
    return {
        "users": _all(db, "id, created_at", "SELECT id, created_at FROM users WHERE tenant_id = %s AND id = %s",
                      (tenant, user)),
        "documents": _all(db, rows.EXPORT_DOCUMENT_COLUMNS, f"SELECT {rows.EXPORT_DOCUMENT_COLUMNS} FROM documents "
                          "WHERE tenant_id = %s AND user_id = %s ORDER BY seq", (tenant, user)),
        "conversations": _all(db, rows.EXPORT_CONVERSATION_COLUMNS, f"SELECT {rows.EXPORT_CONVERSATION_COLUMNS} FROM conversations "
                              "WHERE tenant_id = %s AND user_id = %s ORDER BY seq", (tenant, user)),
        "messages": _messages(db, tenant, user),
        "review_events": _all(db, rows.EXPORT_EVENT_COLUMNS, f"SELECT {rows.EXPORT_EVENT_COLUMNS} FROM review_events "
                              "WHERE tenant_id = %s AND reviewer_id = %s ORDER BY seq", (tenant, user)),
        "jobs": _all(db, rows.EXPORT_JOB_COLUMNS, f"SELECT {rows.EXPORT_JOB_COLUMNS} FROM jobs WHERE tenant_id = %s AND requested_by = %s "
                     "ORDER BY seq", (tenant, user)),
        "erasure_ledger": _all(db, rows.EXPORT_LEDGER_COLUMNS, f"SELECT {rows.EXPORT_LEDGER_COLUMNS} FROM erasure_ledger "
                               "WHERE tenant_id = %s AND requested_by = %s ORDER BY seq", (tenant, user)),
    }


def _recipient_sections(db: PgSession, tenant: str, channel: str,
                        address: str) -> Dict[str, Tuple[Dict[str, Any], ...]]:
    key = (tenant, channel, address)
    return {
        "alert_recipients": _all(db, rows.EXPORT_RECIPIENT_COLUMNS, f"SELECT {rows.EXPORT_RECIPIENT_COLUMNS} FROM alert_recipients "
                                 "WHERE tenant_id = %s AND channel = %s AND address = %s ORDER BY seq", key),
        "alert_log": _all(db, rows.EXPORT_LOG_COLUMNS, f"SELECT {rows.EXPORT_LOG_COLUMNS} FROM alert_log "
                          "WHERE tenant_id = %s AND channel = %s AND recipient = %s ORDER BY seq", key),
        "alert_outbox": _all(db, rows.EXPORT_OUTBOX_COLUMNS, f"SELECT {rows.EXPORT_OUTBOX_COLUMNS} FROM alert_outbox "
                             "WHERE tenant_id = %s AND channel = %s AND recipient = %s ORDER BY created_at, id", key),
    }


def _append(db: PgSession, ledger_id: str, tenant: str, kind: str, alias: str, requested_by: str, erased_at: str,
            counts: Mapping[str, int]) -> LedgerEntry:
    row = db.execute(
        f"INSERT INTO erasure_ledger ({rows.LEDGER_COLUMNS}) VALUES (%s, %s, %s, %s, %s, %s, %s) "
        f"RETURNING {rows.LEDGER_COLUMNS}",
        (ledger_id, tenant, kind, alias, requested_by, erased_at, json.dumps(counts, sort_keys=True))).fetchone()
    assert row is not None                                   # an insert with RETURNING always returns its row
    return rows.to_ledger_entry(row)


class PostgresPrivacyRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def user_footprint(self, user_id: str, *, tenant_id: Optional[str] = None) -> Footprint:
        tenant = resolve_tenant(tenant_id)
        require_text("user_footprint", "user_id", user_id)
        with tenant_session(self._connect, tenant) as db:
            return Footprint(_user_sections(db, tenant, user_id))

    def recipient_footprint(self, channel: str, address: str, *, tenant_id: Optional[str] = None) -> Footprint:
        tenant = resolve_tenant(tenant_id)
        kind, target = prepare.recipient(channel, address)
        with tenant_session(self._connect, tenant) as db:
            return Footprint(_recipient_sections(db, tenant, kind, target))

    def erase_user(self, user_id: str, *, alias_for: Callable[[str], str], requested_by: str,
                   tenant_id: Optional[str] = None) -> LedgerEntry:
        tenant = resolve_tenant(tenant_id)
        require_text("erase_user", "user_id", user_id)
        require_text("erase_user", "requested_by", requested_by)
        erased_at = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            db.execute("SELECT id FROM documents WHERE tenant_id = %s AND user_id = %s ORDER BY id FOR UPDATE",
                       (tenant, user_id))
            # then the user: no job, conversation or document can be added for them from here to the commit (ADR 0020).
            # Writers that hold the row (a foreign key) wait on the row, a job creation waits on the advisory lock.
            lock_user(db, tenant, user_id, exclusive=True)
            db.execute("SELECT 1 AS found FROM users WHERE tenant_id = %s AND id = %s FOR UPDATE", (tenant, user_id))
            sections = _user_sections(db, tenant, user_id)
            if not any(rows_ for name, rows_ in sections.items() if name != "erasure_ledger"):
                raise NotFound("user not found")                # fixed: the subject is an identity-provider id, maybe an email
            if _count(db, "SELECT COUNT(*) AS n FROM jobs WHERE tenant_id = %s AND requested_by = %s "
                      "AND status = ANY(%s::text[])", (tenant, user_id, _ACTIVE_JOB)):
                raise ErasureBlocked("a job of the user is queued or running")
            ledger_id = str(uuid.uuid4())
            alias = require_text("erase_user", "alias", alias_for(ledger_id))
            if sections["documents"]:                  # the document keeps an owner: the alias, as a user of its own
                db.execute("INSERT INTO users (tenant_id, id) VALUES (%s, %s) ON CONFLICT (tenant_id, id) DO NOTHING",
                           (tenant, alias))
            messages = db.execute(
                "DELETE FROM messages WHERE tenant_id = %s AND conversation_id IN "
                "(SELECT id FROM conversations WHERE tenant_id = %s AND user_id = %s)", (tenant, tenant, user_id)).rowcount
            conversations = db.execute("DELETE FROM conversations WHERE tenant_id = %s AND user_id = %s",
                                       (tenant, user_id)).rowcount
            documents = db.execute("UPDATE documents SET user_id = %s WHERE tenant_id = %s AND user_id = %s",
                                   (alias, tenant, user_id)).rowcount
            jobs = db.execute("UPDATE jobs SET requested_by = %s WHERE tenant_id = %s AND requested_by = %s",
                              (alias, tenant, user_id)).rowcount
            users = db.execute("DELETE FROM users WHERE tenant_id = %s AND id = %s", (tenant, user_id)).rowcount
            counts = {"conversations": conversations, "messages": messages, "documents": documents, "jobs": jobs,
                      "users": users, "retained_review_events": len(sections["review_events"])}
            return _append(db, ledger_id, tenant, USER, alias, requested_by, erased_at, counts)

    def erase_recipient(self, channel: str, address: str, *, alias_for: Callable[[str], str], requested_by: str,
                        tenant_id: Optional[str] = None) -> LedgerEntry:
        tenant = resolve_tenant(tenant_id)
        kind, target = prepare.recipient(channel, address)
        require_text("erase_recipient", "requested_by", requested_by)
        erased_at = format_timestamp(self._clock())
        key = (tenant, kind, target)
        with tenant_session(self._connect, tenant) as db:
            sections = _recipient_sections(db, tenant, kind, target)
            if not any(sections.values()):
                raise NotFound("recipient not found")
            if _count(db, "SELECT COUNT(*) AS n FROM alert_outbox WHERE tenant_id = %s AND channel = %s "
                      "AND recipient = %s AND status = 'sending'", key):
                raise ErasureBlocked("an alert to the recipient is being sent")
            ledger_id = str(uuid.uuid4())
            alias = require_text("erase_recipient", "alias", alias_for(ledger_id))
            # a delivery that has not happened yet must never happen: delete it, do not keep it under the alias
            dropped = db.execute("DELETE FROM alert_outbox WHERE tenant_id = %s AND channel = %s AND recipient = %s "
                                 "AND status IN ('pending', 'failed')", key).rowcount
            outbox = db.execute(
                "UPDATE alert_outbox SET recipient = %s, last_error = replace(last_error, %s, %s) "
                "WHERE tenant_id = %s AND channel = %s AND recipient = %s", (alias, target, alias, *key)).rowcount
            log = db.execute(
                "UPDATE alert_log SET recipient = %s, error = replace(error, %s, %s) "
                "WHERE tenant_id = %s AND channel = %s AND recipient = %s", (alias, target, alias, *key)).rowcount
            recipients = db.execute("DELETE FROM alert_recipients WHERE tenant_id = %s AND channel = %s "
                                    "AND address = %s", key).rowcount
            counts = {"recipients": recipients, "alert_log": log, "outbox_aliased": outbox, "outbox_dropped": dropped}
            return _append(db, ledger_id, tenant, RECIPIENT, alias, requested_by, erased_at, counts)

    def list_ledger(self, *, tenant_id: Optional[str] = None) -> List[LedgerEntry]:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(f"SELECT {rows.LEDGER_COLUMNS} FROM erasure_ledger WHERE tenant_id = %s ORDER BY seq",
                               (tenant,)).fetchall()
        return [rows.to_ledger_entry(r) for r in found]

    def erased_users(self, *, tenant_id: Optional[str] = None) -> Mapping[str, str]:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute("SELECT alias, MAX(erased_at) AS erased_at FROM erasure_ledger "
                               "WHERE tenant_id = %s AND subject_kind = 'user' GROUP BY alias", (tenant,)).fetchall()
        return {str(r["alias"]): str(r["erased_at"]) for r in found}
