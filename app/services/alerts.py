"""Alert recipients, channel status and dispatch (replaces the Avvisi page logic of the Streamlit module).

Deadlines, recipients, the delivery outbox and the alert log are those of `ctx.tenant_id`, read through the
repositories of the selected backend (ADR 0007): one tenant's deadlines are never sent to another's recipients. The SMTP
and SMS accounts belong to the installation. Principle 5 stays in the dispatcher: an unconfigured channel is counted as
simulated and never logs `sent`. Every real send, manual or scheduled, claims its deliveries first (ADR 0012).
"""
from __future__ import annotations

import dataclasses
import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from app.alerts.dispatcher import DispatchReadiness, check_dispatch_readiness, dispatch_alerts
from app.alerts.notifiers import SmtpEmailNotifier, TwilioSmsNotifier
from app.domain.alerts import AlertKey, DeliveryState, OutboxClaim
from app.services.context import ServiceContext
from app.services.dashboard import capture_kpi_snapshot
from app.services.errors import DispatchBlocked, InvalidRecipient
from app.services.results import ChannelStatus, DispatchResult, TenantDispatch

logger = logging.getLogger(__name__)

CHANNELS = ("email", "sms")
MIN_PHONE_CHARS = 8

__all__ = ["DispatchReadiness", "add_recipient", "clear_recipients", "dispatch_all_tenants", "list_recipients",
           "notifier_status", "readiness", "remove_recipient", "scheduled_dispatch", "send_alerts",
           "simulate_dispatch", "skipped_deadline_count"]


def _active_deadlines(ctx: ServiceContext) -> List[Dict[str, Any]]:
    """The tenant's active deadlines in the shape the scanner reads."""
    return [{"id": d.deadline_id, "module_id": d.module_id, "description": d.description, "due_date": d.due_date,
             "thresholds": list(d.thresholds), "source_document": d.source_document, "source_page": d.source_page}
            for d in ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id)]


class _TenantLedger:
    """The context's delivery outbox behind the dispatcher's `AlertLedger`."""

    def __init__(self, ctx: ServiceContext) -> None:
        self._ctx = ctx

    def unavailable(self, keys: Sequence[AlertKey]) -> Mapping[AlertKey, DeliveryState]:
        return self._ctx.repos.outbox.unavailable(keys, tenant_id=self._ctx.tenant_id)

    def enqueue(self, keys: Sequence[AlertKey]) -> None:
        self._ctx.repos.outbox.enqueue(keys, tenant_id=self._ctx.tenant_id)

    def claim(self, keys: Sequence[AlertKey]) -> OutboxClaim:
        return self._ctx.repos.outbox.claim(keys, stale_after_seconds=self._ctx.alert_claim_timeout_seconds,
                                            tenant_id=self._ctx.tenant_id)

    def finish(self, token: str, state: DeliveryState, error: Optional[str] = None) -> None:
        self._ctx.repos.outbox.finish(token, state, error=error, tenant_id=self._ctx.tenant_id)


def notifier_status() -> Tuple[ChannelStatus, ChannelStatus]:
    """Which channels can really send, and which environment variables are missing (names only, never values)."""
    email, sms = SmtpEmailNotifier(), TwilioSmsNotifier()
    return (ChannelStatus("Email", email.configured, tuple(email.missing_settings())),
            ChannelStatus("SMS", sms.configured, tuple(sms.missing_settings())))


def add_recipient(ctx: ServiceContext, channel: str, address: str) -> None:
    """Register (or reactivate) a recipient of the tenant. An email needs an `@` and a `.`; a phone number at least 8
    characters. Raises `InvalidRecipient` and stores nothing otherwise."""
    clean = address.strip()
    if channel not in CHANNELS:
        raise InvalidRecipient(f"Canale non supportato: {channel}")
    valid = ("@" in clean and "." in clean) if channel == "email" else len(clean) >= MIN_PHONE_CHARS
    if not clean or not valid:
        raise InvalidRecipient("Inserisci un indirizzo email o un numero di telefono valido.")
    try:
        ctx.repos.recipients.add(channel, clean, tenant_id=ctx.tenant_id)
    except Exception:  # noqa: BLE001 - a locked or unreachable store; the address is never logged
        logger.exception("add_recipient_failed channel=%s", channel)
        raise InvalidRecipient("Impossibile salvare il destinatario.") from None


def list_recipients(ctx: ServiceContext) -> List[Dict[str, Any]]:
    """The tenant's active recipients: `id`, `channel`, `address`."""
    return [{"id": r.recipient_id, "channel": r.channel, "address": r.address}
            for r in ctx.repos.recipients.list_active(tenant_id=ctx.tenant_id)]


def remove_recipient(ctx: ServiceContext, recipient_id: str) -> bool:
    if not recipient_id.strip():
        return False
    return ctx.repos.recipients.deactivate(recipient_id, tenant_id=ctx.tenant_id)


def clear_recipients(ctx: ServiceContext) -> int:
    return ctx.repos.recipients.deactivate_all(tenant_id=ctx.tenant_id)


def readiness(ctx: ServiceContext) -> DispatchReadiness:
    """Why a real dispatch would (not) send anything. Sends and writes nothing."""
    return check_dispatch_readiness(today=ctx.today(), deadlines=_active_deadlines(ctx),
                                    recipients=list_recipients(ctx), ledger=_TenantLedger(ctx))


def simulate_dispatch(ctx: ServiceContext) -> DispatchResult:
    """Dry run: counts what would go out, sends nothing, writes nothing to the alert log."""
    stats = dispatch_alerts(today=ctx.today(), dry_run=True, deadlines=_active_deadlines(ctx),
                            recipients=list_recipients(ctx), ledger=_TenantLedger(ctx))
    return DispatchResult(stats=stats, errors=(), dry_run=True)


def send_alerts(ctx: ServiceContext) -> DispatchResult:
    """Real dispatch. Raises `DispatchBlocked` (with the reasons) instead of sending when the readiness check reports
    blockers; send failures come back as messages in `errors`."""
    rows = _active_deadlines(ctx)                       # read once: the check and the send see the same inputs
    recipients, ledger = list_recipients(ctx), _TenantLedger(ctx)
    ready = check_dispatch_readiness(today=ctx.today(), deadlines=rows, recipients=recipients, ledger=ledger)
    if not ready.can_send:
        raise DispatchBlocked(ready.blockers)
    errors: List[str] = []
    stats = dispatch_alerts(today=ctx.today(), dry_run=False, errors=errors, deadlines=rows, recipients=recipients,
                            ledger=ledger)
    return DispatchResult(stats=stats, errors=tuple(errors), dry_run=False)


def skipped_deadline_count(ctx: ServiceContext) -> int:
    """Active deadlines of other tenants, which a dispatch for this context never reads. A number only."""
    return ctx.repos.deadlines.count_active_other_tenants(tenant_id=ctx.tenant_id)


def scheduled_dispatch(ctx: ServiceContext, *, dry_run: bool, record_kpis: bool = True) -> Dict[str, int]:
    """The daily unattended run of one tenant: no readiness gate, so "nothing to send" is a normal result. A real run
    also saves the tenant's KPI snapshot (ADR 0014); `record_kpis=False` is for a run whose `today` is not the real
    date."""
    if record_kpis and not dry_run:
        capture_kpi_snapshot(ctx)
    return dispatch_alerts(today=ctx.today(), dry_run=dry_run, deadlines=_active_deadlines(ctx),
                           recipients=list_recipients(ctx), ledger=_TenantLedger(ctx))


def dispatch_all_tenants(ctx: ServiceContext, *, dry_run: bool,
                         record_kpis: bool = True) -> Tuple[TenantDispatch, ...]:
    """`scheduled_dispatch` for every tenant with an active deadline, each with its own deadlines, recipients and
    deliveries (ADR 0012). `ctx.tenant_id` is ignored. A tenant whose run raises is reported and the others still run.
    `record_kpis` is passed to each run."""
    if ctx.tenants is None:
        raise RuntimeError("this context has no tenant directory: build it with build_default_context()")
    outcomes: List[TenantDispatch] = []
    for tenant in ctx.tenants.tenants_with_active_deadlines():
        try:
            stats = scheduled_dispatch(dataclasses.replace(ctx, tenant_id=tenant), dry_run=dry_run,
                                       record_kpis=record_kpis)
        except Exception:  # noqa: BLE001 - one tenant's store or data must not silence the others
            logger.exception("tenant_dispatch_failed tenant=%s", tenant)
            outcomes.append(TenantDispatch(tenant, {}, failed=True))
        else:
            outcomes.append(TenantDispatch(tenant, stats))
    return tuple(outcomes)
