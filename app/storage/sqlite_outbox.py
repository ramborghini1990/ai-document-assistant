"""SQLite `AlertOutboxRepository` (ADR 0012). Every write takes SQLite's write lock first, so what a claim reads cannot
change before it writes."""
from __future__ import annotations

import sqlite3
import uuid
from dataclasses import astuple
from datetime import timedelta
from typing import Dict, List, Optional, Sequence

from app.domain.alerts import AlertKey, DeliveryState, OutboxClaim
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection, write_connection
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text

_KEY = ("tenant_id = ? AND deadline_id = ? AND due_date = ? AND threshold_days = ? AND channel = ? "
        "AND recipient = ?")
_SENT_LOGGED = f"SELECT 1 FROM alert_log WHERE {_KEY} AND status = 'sent'"
_CLOSED = (DeliveryState.SENDING, DeliveryState.SENT, DeliveryState.UNKNOWN)


def _add(conn: sqlite3.Connection, tenant: str, key: prepare.LogEntry, stamp: str) -> int:
    """A `pending` row, unless the key has one already or was logged as sent."""
    return int(conn.execute(
        "INSERT INTO alert_outbox (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, "
        "created_at, updated_at) SELECT ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ? "
        f"WHERE NOT EXISTS ({_SENT_LOGGED}) "
        "ON CONFLICT (tenant_id, deadline_id, due_date, threshold_days, channel, recipient) DO NOTHING",
        (str(uuid.uuid4()), tenant, *key, stamp, stamp, tenant, *key)).rowcount)


def _closed_state(conn: sqlite3.Connection, tenant: str, key: prepare.LogEntry) -> Optional[DeliveryState]:
    if conn.execute(_SENT_LOGGED, (tenant, *key)).fetchone() is not None:
        return DeliveryState.SENT
    row = conn.execute(f"SELECT status FROM alert_outbox WHERE {_KEY}", (tenant, *key)).fetchone()
    if row is None:
        return None
    state = DeliveryState(row["status"])
    return state if state in _CLOSED else None


def _log(conn: sqlite3.Connection, tenant: str, key: prepare.LogEntry, status: str, error: Optional[str],
         stamp: str) -> None:
    conn.execute(
        "INSERT INTO alert_log (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, "
        "error, sent_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(tenant_id, deadline_id, due_date, threshold_days, channel, recipient) "
        "WHERE status = 'sent' DO NOTHING",
        (str(uuid.uuid4()), tenant, *key, status, error, stamp))


class SqliteAlertOutboxRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def enqueue(self, keys: Sequence[AlertKey], *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        wanted = prepare.alert_keys("enqueue", keys)
        stamp = format_timestamp(self._clock())
        with write_connection() as conn:
            return sum(_add(conn, tenant, key, stamp) for key in wanted)

    def unavailable(self, keys: Sequence[AlertKey], *,
                    tenant_id: Optional[str] = None) -> Dict[AlertKey, DeliveryState]:
        tenant = resolve_tenant(tenant_id)
        wanted = prepare.alert_keys("unavailable", keys)
        found: Dict[AlertKey, DeliveryState] = {}
        with connection() as conn:
            for key in wanted:
                state = _closed_state(conn, tenant, key)
                if state is not None:
                    found[AlertKey(*key)] = state
        return found

    def claim(self, keys: Sequence[AlertKey], *, stale_after_seconds: int,
              tenant_id: Optional[str] = None) -> OutboxClaim:
        tenant = resolve_tenant(tenant_id)
        wanted = prepare.alert_keys("claim", keys)
        timeout = prepare.claim_timeout(stale_after_seconds)
        moment = self._clock()
        stamp, cutoff = format_timestamp(moment), format_timestamp(moment - timedelta(seconds=timeout))
        token = str(uuid.uuid4())
        claimed: List[AlertKey] = []
        abandoned: List[AlertKey] = []
        refused: Dict[AlertKey, DeliveryState] = {}
        with write_connection() as conn:
            for key in wanted:
                _add(conn, tenant, key, stamp)
                expired = conn.execute(
                    "UPDATE alert_outbox SET status = 'unknown', last_error = ?, updated_at = ? "
                    f"WHERE {_KEY} AND status = 'sending' AND claimed_at < ?",
                    (prepare.ABANDONED_CLAIM, stamp, tenant, *key, cutoff))
                if expired.rowcount == 1:
                    _log(conn, tenant, key, DeliveryState.UNKNOWN.value, prepare.ABANDONED_CLAIM, stamp)
                    abandoned.append(AlertKey(*key))
                taken = conn.execute(
                    "UPDATE alert_outbox SET status = 'sending', claim_token = ?, claimed_at = ?, "
                    "attempts = attempts + 1, last_error = NULL, updated_at = ? "
                    f"WHERE {_KEY} AND status IN ('pending', 'failed') AND NOT EXISTS ({_SENT_LOGGED})",
                    (token, stamp, stamp, tenant, *key, tenant, *key))
                if taken.rowcount == 1:
                    claimed.append(AlertKey(*key))
                else:
                    refused[AlertKey(*key)] = _closed_state(conn, tenant, key) or DeliveryState.SENDING
        return OutboxClaim(token, tuple(claimed), refused, tuple(abandoned))

    def finish(self, token: str, state: DeliveryState, *, error: Optional[str] = None,
               tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("finish", "token", token)
        status, reason = prepare.delivery_outcome(state, error)
        stamp = format_timestamp(self._clock())
        with write_connection() as conn:
            held = conn.execute(
                f"SELECT {rows.ALERT_KEY_COLUMNS} FROM alert_outbox WHERE tenant_id = ? AND claim_token = ? "
                f"AND status IN ('sending', 'unknown') ORDER BY {rows.ALERT_KEY_COLUMNS}", (tenant, token)).fetchall()
            for row in held:
                key = astuple(rows.to_alert_key(row))
                conn.execute(
                    f"UPDATE alert_outbox SET status = ?, last_error = ?, updated_at = ? WHERE {_KEY}",
                    (status, reason, stamp, tenant, *key))
                _log(conn, tenant, key, status, reason, stamp)
        return len(held)
