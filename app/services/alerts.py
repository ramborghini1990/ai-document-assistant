"""Alert recipients, channel status and dispatch (replaces the Avvisi page logic of the Streamlit module).

The deadlines are read through `repos.deadlines.list_active`, so they come from the selected backend (ADR 0004).
The recipients and the alert log are still installation-wide SQLite tables (no `tenant_id`, ADR 0001 follow-ups):
only the default tenant's deadlines may be dispatched to them. Principle 5 stays in the dispatcher: an unconfigured
channel is counted as simulated and never logs `sent`.
"""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Tuple

from app.alerts.dispatcher import DispatchReadiness, check_dispatch_readiness, dispatch_alerts
from app.alerts.notifiers import SmtpEmailNotifier, TwilioSmsNotifier
from app.alerts.store import add_recipient as store_add_recipient
from app.alerts.store import deactivate_all_recipients, deactivate_recipient_by_id, get_active_recipients
from app.services.context import ServiceContext
from app.services.errors import DispatchBlocked, InvalidRecipient
from app.services.identity import is_default_tenant
from app.services.results import ChannelStatus, DispatchResult

CHANNELS = ("email", "sms")
MIN_PHONE_CHARS = 8
OTHER_TENANT_BLOCKER = ("Gli avvisi sono disponibili solo per il tenant predefinito: destinatari e registro degli "
                        "invii sono comuni a tutta l'installazione.")

__all__ = ["DispatchReadiness", "add_recipient", "clear_recipients", "list_recipients", "notifier_status",
           "readiness", "remove_recipient", "scheduled_dispatch", "send_alerts", "simulate_dispatch",
           "skipped_deadline_count"]


def _active_deadlines(ctx: ServiceContext) -> List[Dict[str, Any]]:
    """The tenant's active deadlines in the shape the scanner reads. Raises `DispatchBlocked` for any tenant but the
    default one, whose deadlines alone belong with the installation's recipients."""
    if not is_default_tenant(ctx):
        raise DispatchBlocked((OTHER_TENANT_BLOCKER,))
    return [{"id": d.deadline_id, "module_id": d.module_id, "description": d.description, "due_date": d.due_date,
             "thresholds": list(d.thresholds), "source_document": d.source_document, "source_page": d.source_page}
            for d in ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id)]


def notifier_status() -> Tuple[ChannelStatus, ChannelStatus]:
    """Which channels can really send, and which environment variables are missing (names only, never values)."""
    email, sms = SmtpEmailNotifier(), TwilioSmsNotifier()
    return (ChannelStatus("Email", email.configured, tuple(email.missing_settings())),
            ChannelStatus("SMS", sms.configured, tuple(sms.missing_settings())))


def add_recipient(channel: str, address: str) -> None:
    """Register (or reactivate) a recipient. An email needs an `@` and a `.`; a phone number at least 8 characters.
    Raises `InvalidRecipient` and stores nothing otherwise."""
    clean = address.strip()
    if channel not in CHANNELS:
        raise InvalidRecipient(f"Canale non supportato: {channel}")
    valid = ("@" in clean and "." in clean) if channel == "email" else len(clean) >= MIN_PHONE_CHARS
    if not clean or not valid:
        raise InvalidRecipient("Inserisci un indirizzo email o un numero di telefono valido.")
    if not store_add_recipient(str(uuid.uuid4()), channel, clean):
        raise InvalidRecipient("Impossibile salvare il destinatario.")


def list_recipients() -> List[Dict[str, Any]]:
    return get_active_recipients()


def remove_recipient(recipient_id: str) -> bool:
    return deactivate_recipient_by_id(recipient_id)


def clear_recipients() -> int:
    return deactivate_all_recipients()


def readiness(ctx: ServiceContext) -> DispatchReadiness:
    """Why a real dispatch would (not) send anything. Sends and writes nothing."""
    return check_dispatch_readiness(today=ctx.today(), deadlines=_active_deadlines(ctx))


def simulate_dispatch(ctx: ServiceContext) -> DispatchResult:
    """Dry run: counts what would go out, sends nothing, writes nothing to the alert log."""
    stats = dispatch_alerts(today=ctx.today(), dry_run=True, deadlines=_active_deadlines(ctx))
    return DispatchResult(stats=stats, errors=(), dry_run=True)


def send_alerts(ctx: ServiceContext) -> DispatchResult:
    """Real dispatch. Raises `DispatchBlocked` (with the reasons) instead of sending when the readiness check reports
    blockers; send failures come back as messages in `errors`."""
    rows = _active_deadlines(ctx)                       # read once: the check and the send see the same deadlines
    ready = check_dispatch_readiness(today=ctx.today(), deadlines=rows)
    if not ready.can_send:
        raise DispatchBlocked(ready.blockers)
    errors: List[str] = []
    stats = dispatch_alerts(today=ctx.today(), dry_run=False, errors=errors, deadlines=rows)
    return DispatchResult(stats=stats, errors=tuple(errors), dry_run=False)


def skipped_deadline_count(ctx: ServiceContext) -> int:
    """Active deadlines of other tenants, which a dispatch for this context never reads. A number only."""
    return ctx.repos.deadlines.count_active_other_tenants(tenant_id=ctx.tenant_id)


def scheduled_dispatch(ctx: ServiceContext, *, dry_run: bool) -> Dict[str, int]:
    """The daily unattended run (alerts CLI): no readiness gate, so "nothing to send" is a normal result."""
    return dispatch_alerts(today=ctx.today(), dry_run=dry_run, deadlines=_active_deadlines(ctx))
