"""SQLite `RecipientRepository` and `AlertLogRepository` (ADR 0007)."""
from __future__ import annotations

import uuid
from typing import List, Optional

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.errors import AlertAlreadySent
from app.storage.protocols import StoredRecipient
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class SqliteRecipientRepository:
    def add(self, channel: str, address: str, *, tenant_id: Optional[str] = None) -> StoredRecipient:
        tenant = resolve_tenant(tenant_id)
        kind, target = prepare.recipient(channel, address)
        with connection() as conn:
            conn.execute(
                "INSERT INTO alert_recipients (id, tenant_id, channel, address, active) VALUES (?, ?, ?, ?, 1) "
                "ON CONFLICT(tenant_id, channel, address) DO UPDATE SET active = 1",
                (str(uuid.uuid4()), tenant, kind, target))
            row = conn.execute(
                f"SELECT {rows.RECIPIENT_COLUMNS} FROM alert_recipients "
                "WHERE tenant_id = ? AND channel = ? AND address = ?", (tenant, kind, target)).fetchone()
            return rows.to_recipient(row)

    def list_active(self, channel: Optional[str] = None, *,
                    tenant_id: Optional[str] = None) -> List[StoredRecipient]:
        tenant = resolve_tenant(tenant_id)
        sql = f"SELECT {rows.RECIPIENT_COLUMNS} FROM alert_recipients WHERE tenant_id = ? AND active = 1"
        params = [tenant]
        if channel is not None:
            sql += " AND channel = ?"
            params.append(prepare.channel("list_active", channel))
        with connection() as conn:
            return [rows.to_recipient(r) for r in conn.execute(sql + " ORDER BY rowid ASC", params).fetchall()]

    def deactivate(self, recipient_id: str, *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("deactivate", "recipient_id", recipient_id)
        with connection() as conn:
            cur = conn.execute("UPDATE alert_recipients SET active = 0 WHERE id = ? AND tenant_id = ? AND active = 1",
                               (recipient_id, tenant))
            return bool(cur.rowcount == 1)

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with connection() as conn:
            return int(conn.execute("UPDATE alert_recipients SET active = 0 WHERE tenant_id = ? AND active = 1",
                                    (tenant,)).rowcount)


class SqliteAlertLogRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def was_sent(self, deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str, *,
                 tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        key = prepare.log_key("was_sent", deadline_id, due_date, threshold_days, channel, recipient)
        with connection() as conn:
            return conn.execute(
                "SELECT 1 FROM alert_log WHERE tenant_id = ? AND deadline_id = ? AND due_date = ? "
                "AND threshold_days = ? AND channel = ? AND recipient = ? AND status = 'sent'",
                (tenant, *key)).fetchone() is not None

    def record(self, deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str, status: str,
               *, error: Optional[str] = None, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        key = prepare.log_key("record", deadline_id, due_date, threshold_days, channel, recipient)
        outcome = prepare.log_outcome(status, error)
        stamp = format_timestamp(self._clock())
        with connection() as conn:
            cur = conn.execute(
                "INSERT INTO alert_log (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, "
                "status, error, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(tenant_id, deadline_id, due_date, threshold_days, channel, recipient) "
                "WHERE status = 'sent' DO NOTHING",
                (str(uuid.uuid4()), tenant, *key, *outcome, stamp))
            if cur.rowcount != 1:
                raise AlertAlreadySent(f"alert for deadline {deadline_id!r} is already logged as sent")
