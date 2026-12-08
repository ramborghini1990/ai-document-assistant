"""PostgreSQL `AlertOutboxRepository`: same contract as `sqlite_outbox.py` (ADR 0012).

Under READ COMMITTED a conditional `UPDATE` waits for a concurrent writer of the same row and then re-reads it, so of two
claims exactly one matches. Keys are written in one order (`prepare.alert_keys`; the columns compare as `COLLATE "C"`),
so claims that overlap cannot deadlock.
"""
from __future__ import annotations

import uuid
from dataclasses import astuple
from datetime import timedelta
from typing import Dict, List, Optional, Sequence

from app.domain.alerts import AlertKey, DeliveryState, OutboxClaim
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.pg_connection import Connect, PgSession, connection, tenant_session
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text

# Whole statements, written out: the only text ever put into one is a column list. The key parameters, in every
# statement: tenant, deadline, due date, threshold, channel, recipient.
_SENT_LOGGED = ("SELECT 1 AS found FROM alert_log WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s "
                "AND threshold_days = %s AND channel = %s AND recipient = %s AND status = 'sent'")
_ADD = ("INSERT INTO alert_outbox (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, "
        "created_at, updated_at) SELECT %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s "
        "WHERE NOT EXISTS (SELECT 1 FROM alert_log WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s "
        "AND threshold_days = %s AND channel = %s AND recipient = %s AND status = 'sent') "
        "ON CONFLICT (tenant_id, deadline_id, due_date, threshold_days, channel, recipient) DO NOTHING RETURNING id")
_STATE = ("SELECT status FROM alert_outbox WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s "
          "AND threshold_days = %s AND channel = %s AND recipient = %s")
_EXPIRE = ("UPDATE alert_outbox SET status = 'unknown', last_error = %s, updated_at = %s "
           "WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s AND threshold_days = %s AND channel = %s "
           "AND recipient = %s AND status = 'sending' AND claimed_at < %s")
_TAKE = ("UPDATE alert_outbox SET status = 'sending', claim_token = %s, claimed_at = %s, attempts = attempts + 1, "
         "last_error = NULL, updated_at = %s "
         "WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s AND threshold_days = %s AND channel = %s "
         "AND recipient = %s AND status IN ('pending', 'failed') "
         "AND NOT EXISTS (SELECT 1 FROM alert_log WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s "
         "AND threshold_days = %s AND channel = %s AND recipient = %s AND status = 'sent')")
_SETTLE = ("UPDATE alert_outbox SET status = %s, last_error = %s, updated_at = %s "
           "WHERE tenant_id = %s AND deadline_id = %s AND due_date = %s AND threshold_days = %s AND channel = %s "
           "AND recipient = %s")
_APPEND_LOG = ("INSERT INTO alert_log (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, "
               "error, sent_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
               "ON CONFLICT (tenant_id, deadline_id, due_date, threshold_days, channel, recipient) "
               "WHERE status = 'sent' DO NOTHING")
_CLOSED = (DeliveryState.SENDING, DeliveryState.SENT, DeliveryState.UNKNOWN)


def _add(db: PgSession, tenant: str, key: prepare.LogEntry, stamp: str) -> int:
    """A `pending` row, unless the key has one already or was logged as sent."""
    added = db.execute(_ADD, (str(uuid.uuid4()), tenant, *key, stamp, stamp, tenant, *key)).fetchone()
    return 0 if added is None else 1


def _closed_state(db: PgSession, tenant: str, key: prepare.LogEntry) -> Optional[DeliveryState]:
    if db.execute(_SENT_LOGGED, (tenant, *key)).fetchone() is not None:
        return DeliveryState.SENT
    row = db.execute(_STATE, (tenant, *key)).fetchone()
    if row is None:
        return None
    state = DeliveryState(row["status"])
    return state if state in _CLOSED else None


def _log(db: PgSession, tenant: str, key: prepare.LogEntry, status: str, error: Optional[str], stamp: str) -> None:
    db.execute(_APPEND_LOG, (str(uuid.uuid4()), tenant, *key, status, error, stamp))


class PostgresAlertOutboxRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def enqueue(self, keys: Sequence[AlertKey], *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        wanted = prepare.alert_keys("enqueue", keys)
        stamp = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            return sum(_add(db, tenant, key, stamp) for key in wanted)

    def unavailable(self, keys: Sequence[AlertKey], *,
                    tenant_id: Optional[str] = None) -> Dict[AlertKey, DeliveryState]:
        tenant = resolve_tenant(tenant_id)
        wanted = prepare.alert_keys("unavailable", keys)
        found: Dict[AlertKey, DeliveryState] = {}
        with tenant_session(self._connect, tenant) as db:
            for key in wanted:
                state = _closed_state(db, tenant, key)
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
        with tenant_session(self._connect, tenant) as db:
            for key in wanted:
                _add(db, tenant, key, stamp)
                expired = db.execute(_EXPIRE, (prepare.ABANDONED_CLAIM, stamp, tenant, *key, cutoff))
                if expired.rowcount == 1:
                    _log(db, tenant, key, DeliveryState.UNKNOWN.value, prepare.ABANDONED_CLAIM, stamp)
                    abandoned.append(AlertKey(*key))
                taken = db.execute(_TAKE, (token, stamp, stamp, tenant, *key, tenant, *key))
                if taken.rowcount == 1:
                    claimed.append(AlertKey(*key))
                else:
                    refused[AlertKey(*key)] = _closed_state(db, tenant, key) or DeliveryState.SENDING
        return OutboxClaim(token, tuple(claimed), refused, tuple(abandoned))

    def finish(self, token: str, state: DeliveryState, *, error: Optional[str] = None,
               tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("finish", "token", token)
        status, reason = prepare.delivery_outcome(state, error)
        stamp = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            held = db.execute(
                f"SELECT {rows.ALERT_KEY_COLUMNS} FROM alert_outbox WHERE tenant_id = %s AND claim_token = %s "
                f"AND status IN ('sending', 'unknown') ORDER BY {rows.ALERT_KEY_COLUMNS} FOR UPDATE",
                (tenant, token)).fetchall()
            for row in held:
                key = astuple(rows.to_alert_key(row))
                db.execute(_SETTLE, (status, reason, stamp, tenant, *key))
                _log(db, tenant, key, status, reason, stamp)
        return len(held)
