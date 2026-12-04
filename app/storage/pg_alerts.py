"""PostgreSQL `RecipientRepository` and `AlertLogRepository`: same contract as `sqlite_alerts.py`."""
from __future__ import annotations

import uuid
from typing import List, Optional

from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import AlertAlreadySent
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.protocols import StoredRecipient
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresRecipientRepository:
    def __init__(self, connect: Connect = connection) -> None:
        self._connect = connect

    def add(self, channel: str, address: str, *, tenant_id: Optional[str] = None) -> StoredRecipient:
        tenant = resolve_tenant(tenant_id)
        kind, target = prepare.recipient(channel, address)
        with tenant_session(self._connect, tenant) as db:
            row = db.execute(
                "INSERT INTO alert_recipients (id, tenant_id, channel, address) VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, channel, address) DO UPDATE SET active = TRUE "
                "RETURNING id, tenant_id, channel, address, active",
                (str(uuid.uuid4()), tenant, kind, target)).fetchone()
        assert row is not None                                   # an upsert always returns its row
        return rows.to_recipient(row)

    def list_active(self, channel: Optional[str] = None, *,
                    tenant_id: Optional[str] = None) -> List[StoredRecipient]:
        tenant = resolve_tenant(tenant_id)
        kind = None if channel is None else prepare.channel("list_active", channel)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                f"SELECT {rows.RECIPIENT_COLUMNS} FROM alert_recipients WHERE tenant_id = %s AND active "
                "AND (%s::text IS NULL OR channel = %s) ORDER BY seq ASC", (tenant, kind, kind)).fetchall()
        return [rows.to_recipient(r) for r in found]

    def deactivate(self, recipient_id: str, *, tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        require_text("deactivate", "recipient_id", recipient_id)
        with tenant_session(self._connect, tenant) as db:
            cur = db.execute("UPDATE alert_recipients SET active = FALSE WHERE id = %s AND tenant_id = %s AND active",
                             (recipient_id, tenant))
            return bool(cur.rowcount == 1)

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        with tenant_session(self._connect, tenant) as db:
            cur = db.execute("UPDATE alert_recipients SET active = FALSE WHERE tenant_id = %s AND active", (tenant,))
            return int(cur.rowcount)


class PostgresAlertLogRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def was_sent(self, deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str, *,
                 tenant_id: Optional[str] = None) -> bool:
        tenant = resolve_tenant(tenant_id)
        key = prepare.log_key("was_sent", deadline_id, due_date, threshold_days, channel, recipient)
        with tenant_session(self._connect, tenant) as db:
            return db.execute(
                "SELECT 1 AS found FROM alert_log WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s "
                "AND threshold_days = %s AND channel = %s AND recipient = %s AND status = 'sent'",
                (tenant, *key)).fetchone() is not None

    def record(self, deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str, status: str,
               *, error: Optional[str] = None, tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        key = prepare.log_key("record", deadline_id, due_date, threshold_days, channel, recipient)
        outcome = prepare.log_outcome(status, error)
        stamp = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            stored = db.execute(
                "INSERT INTO alert_log (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, "
                "status, error, sent_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (tenant_id, deadline_id, due_date, threshold_days, channel, recipient) "
                "WHERE status = 'sent' DO NOTHING RETURNING id",
                (str(uuid.uuid4()), tenant, *key, *outcome, stamp)).fetchone()
            if stored is None:
                raise AlertAlreadySent(f"alert for deadline {deadline_id!r} is already logged as sent")
