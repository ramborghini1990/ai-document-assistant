"""Alert recipients, channel status and dispatch (replaces the Avvisi page logic of the Streamlit module).

The recipients table, the alert log and the dispatcher's read of the deadlines are still installation-wide (no
`tenant_id`, ADR 0001 follow-ups): they are wrapped here unchanged. Principle 5 stays in the dispatcher: an
unconfigured channel is counted as simulated and never logs `sent`.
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
from app.services.results import ChannelStatus, DispatchResult

CHANNELS = ("email", "sms")
MIN_PHONE_CHARS = 8

__all__ = ["DispatchReadiness", "add_recipient", "clear_recipients", "list_recipients", "notifier_status",
           "readiness", "remove_recipient", "send_alerts", "simulate_dispatch"]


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
    return check_dispatch_readiness(today=ctx.today())


def simulate_dispatch(ctx: ServiceContext) -> DispatchResult:
    """Dry run: counts what would go out, sends nothing, writes nothing to the alert log."""
    return DispatchResult(stats=dispatch_alerts(today=ctx.today(), dry_run=True), errors=(), dry_run=True)


def send_alerts(ctx: ServiceContext) -> DispatchResult:
    """Real dispatch. Raises `DispatchBlocked` (with the reasons) instead of sending when the readiness check reports
    blockers; send failures come back as messages in `errors`."""
    ready = check_dispatch_readiness(today=ctx.today())
    if not ready.can_send:
        raise DispatchBlocked(ready.blockers)
    errors: List[str] = []
    stats = dispatch_alerts(today=ctx.today(), dry_run=False, errors=errors)
    return DispatchResult(stats=stats, errors=tuple(errors), dry_run=False)
