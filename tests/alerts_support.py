"""The default tenant's recipients and alert log for the dispatcher tests, and the dispatcher run with its stored inputs
in one call, so the tests state only what they check."""
from __future__ import annotations

from app.alerts import dispatcher
from app.alerts.store import get_active_deadlines
from app.storage.factory import build_sqlite_repositories


def add_recipient(channel, address, *, tenant_id=None):
    return build_sqlite_repositories().recipients.add(channel, address, tenant_id=tenant_id)


def active_recipients():
    return [{"id": r.recipient_id, "channel": r.channel, "address": r.address}
            for r in build_sqlite_repositories().recipients.list_active()]


def log_alert(deadline_id, due_date, threshold_days, channel, recipient, status, error=None, *, tenant_id=None):
    build_sqlite_repositories().alert_log.record(deadline_id, due_date, threshold_days, channel, recipient, status,
                                                 error=error, tenant_id=tenant_id)


def was_sent(deadline_id, due_date, threshold_days, channel, recipient, *, tenant_id=None):
    return build_sqlite_repositories().alert_log.was_sent(deadline_id, due_date, threshold_days, channel, recipient,
                                                          tenant_id=tenant_id)


class StoreLedger:
    """The default tenant's delivery outbox, as the alerts service binds it."""

    def __init__(self):
        self._outbox = build_sqlite_repositories().outbox

    def unavailable(self, keys):
        return self._outbox.unavailable(keys)

    def enqueue(self, keys):
        self._outbox.enqueue(keys)

    def claim(self, keys):
        return self._outbox.claim(keys, stale_after_seconds=900)

    def finish(self, token, state, error=None):
        self._outbox.finish(token, state, error=error)


def _inputs():
    return {"deadlines": get_active_deadlines(), "recipients": active_recipients(), "ledger": StoreLedger()}


def dispatch_alerts(today=None, dry_run=False, errors=None):
    return dispatcher.dispatch_alerts(today=today, dry_run=dry_run, errors=errors, **_inputs())


def check_dispatch_readiness(today=None):
    return dispatcher.check_dispatch_readiness(today, **_inputs())
