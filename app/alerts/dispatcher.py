"""Dispatcher: aggregates pending alerts per recipient into a single digest and records the outcome.

A message is sent only after its deliveries are claimed in the tenant's ledger (ADR 0012), so two runs at the same time
never send it twice. A claim that never reports back is left for the ledger to mark `unknown`: it is not sent again.
"""
import logging
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, Union
from datetime import date
from app.config import ALERT_MAX_OVERDUE_DAYS
from app.alerts.scanner import scan_deadlines, Alert
from app.alerts.notifiers import SmtpEmailNotifier, TwilioSmsNotifier
from app.domain.alerts import AlertKey, DeliveryState, OutboxClaim

logger = logging.getLogger(__name__)


class AlertLedger(Protocol):
    """The deliveries of one tenant. The caller binds it to a store; the dispatcher never chooses one."""

    def unavailable(self, keys: Sequence[AlertKey]) -> Mapping[AlertKey, DeliveryState]:
        """The keys that cannot be claimed (`sent`, `sending`, `unknown`). Writes nothing. A failed one is retried."""
        ...

    def enqueue(self, keys: Sequence[AlertKey]) -> None:
        """Record the deliveries that are due as `pending`."""
        ...

    def claim(self, keys: Sequence[AlertKey]) -> OutboxClaim:
        """Take the keys that are free; only those may be sent. Of two callers one gets a key."""
        ...

    def finish(self, token: str, state: DeliveryState, error: Optional[str] = None) -> None:
        """Log the outcome of a real send attempt (never of a dry run or a simulated send)."""
        ...


def _key(alert: Alert, channel: str, address: str) -> AlertKey:
    return AlertKey(alert.deadline_id, alert.due_date, alert.threshold, channel, address)


def _of_channel(recipients: Sequence[Mapping[str, Any]], channel: str) -> List[Mapping[str, Any]]:
    return [r for r in recipients if r["channel"] == channel]


@dataclass(frozen=True)
class DispatchReadiness:
    """Why a real dispatch would (not) send anything, in plain Italian. `blockers` empty <=> `can_send`."""
    can_send: bool
    blockers: Tuple[str, ...]
    warnings: Tuple[str, ...]
    n_deadlines: int
    n_alerts: int            # deadlines that crossed a threshold (or are recently overdue)
    n_email: int
    n_sms: int
    email_configured: bool
    sms_configured: bool
    pending: int             # (alert, recipient) pairs a dispatch could send now, on a configured channel


def check_dispatch_readiness(today: Optional[date] = None, *, deadlines: Sequence[Mapping[str, Any]],
                             recipients: Sequence[Mapping[str, Any]], ledger: AlertLedger) -> DispatchReadiness:
    """
    Dry diagnosis of `dispatch_alerts(dry_run=False)`: no message is sent and nothing is written. Every reason that makes a
    dispatch a silent no-op is reported, so the UI can explain it instead of just disabling the button.

    `deadlines`, `recipients` (active ones, with `channel` and `address`) and `ledger` belong to one tenant: the caller
    reads them. There is no default source.
    """
    rows = [dict(d) for d in deadlines]
    alerts = scan_deadlines(rows, today=today)
    rec_email = _of_channel(recipients, "email")
    rec_sms = _of_channel(recipients, "sms")
    email, sms = SmtpEmailNotifier(), TwilioSmsNotifier()

    blockers: List[str] = []
    warnings: List[str] = []
    if not rows:
        blockers.append("Nessuna scadenza attiva nel registro: esegui l'analisi dei documenti o usa "
                        "«Sincronizza scadenze dai record».")
    elif not alerts:
        blockers.append(f"Ci sono {len(rows)} scadenze attive, ma nessuna ha raggiunto una soglia di avviso o è scaduta "
                        f"da meno di {ALERT_MAX_OVERDUE_DAYS} giorni: oggi non c'è nulla da inviare.")

    def channel_problem(name: str, unreachable: List[Mapping[str, Any]],
                        client: Union[SmtpEmailNotifier, TwilioSmsNotifier]) -> Optional[str]:
        if not unreachable or client.configured:
            return None
        return (f"Canale {name} non configurato: {len(unreachable)} destinatari non raggiungibili. "
                f"Imposta {', '.join(client.missing_settings())} nel file .env (o nei Secrets di Streamlit Cloud) "
                f"e riavvia l'applicazione.")

    problems = [p for p in (channel_problem("email", rec_email, email), channel_problem("SMS", rec_sms, sms)) if p]
    usable_email = rec_email if email.configured else []
    usable_sms = rec_sms if sms.configured else []
    pending = 0
    if not (rec_email or rec_sms):
        blockers.append("Nessun destinatario attivo: aggiungine almeno uno nella sezione «Destinatari».")
    elif not (usable_email or usable_sms):
        blockers.extend(problems)
    else:
        warnings.extend(problems)                                   # the other channel can still go out
        keys = [_key(a, channel, r["address"]) for channel, usable in (("email", usable_email), ("sms", usable_sms))
                for r in usable for a in alerts]
        closed = ledger.unavailable(keys)
        states = list(closed.values())
        pending = len(keys) - len(closed)
        sending, unknown = states.count(DeliveryState.SENDING), states.count(DeliveryState.UNKNOWN)
        if sending:
            warnings.append(f"{sending} invii risultano in corso o interrotti: non vengono ripetuti.")
        if unknown:
            warnings.append(f"{unknown} invii hanno esito sconosciuto (interrotti prima della registrazione) e non "
                            f"vengono ripetuti automaticamente: verificare con i destinatari.")
        # with a claim still open the dispatch is not blocked: running it is what settles an interrupted one
        if alerts and not pending and not sending:
            if unknown:
                blockers.append("Nessun nuovo invio possibile: gli avvisi in soglia risultano già inviati o con esito "
                                "sconosciuto.")
            else:
                blockers.append("Tutti gli avvisi in soglia risultano già inviati a tutti i destinatari "
                                "raggiungibili: nessun nuovo invio necessario.")
    if usable_email and not email.has_credentials:
        warnings.append("SMTP_USER / SMTP_PASSWORD non impostati: l'invio email avverrà senza autenticazione "
                        "(molti provider, es. Gmail, la richiedono).")

    return DispatchReadiness(
        can_send=not blockers, blockers=tuple(blockers), warnings=tuple(warnings), n_deadlines=len(rows),
        n_alerts=len(alerts), n_email=len(rec_email), n_sms=len(rec_sms), email_configured=email.configured,
        sms_configured=sms.configured, pending=pending,
    )


def _reason(error: Exception) -> str:
    """The text of a failed send. A NUL character, which a log store cannot hold, is dropped."""
    return str(error).replace("\x00", "")


def _subject(alerts: Sequence[Alert]) -> str:
    return f"⚠️ Notifica Scadenze ({len(alerts)} adempimenti in scadenza)"


def build_email_digest(alerts: List[Alert]) -> str:
    lines = [
        "AVVISO SCADENZE E CONFORMITÀ NORMATIVA",
        "=====================================",
        f"Totale scadenze in evidenza: {len(alerts)}\n"
    ]
    for a in alerts:
        if a.days_left < 0:
            status_txt = f"SCADUTO DA {-a.days_left} GIORNI"
        elif a.days_left == 0:
            status_txt = "SCADE OGGI!"
        else:
            status_txt = f"Scade tra {a.days_left} giorni"

        lines.append(f"• [{status_txt}] {a.description}")
        lines.append(f"  Data Scadenza: {a.due_date} | Fonte: {a.source} | Modulo: {a.module_id}\n")

    lines.append("Verificare gli adempimenti sulla piattaforma Document Intelligence.")
    return "\n".join(lines)


def _claim(ledger: AlertLedger, keys: Sequence[AlertKey]) -> OutboxClaim:
    claim = ledger.claim(keys)
    for key in claim.abandoned:                  # no address: the deadline and the channel identify the delivery
        logger.warning("alert_delivery_unknown channel=%s deadline_id=%s due_date=%s threshold=%d: an earlier run did "
                       "not record the outcome; the message is not sent again", key.channel, key.deadline_id,
                       key.due_date, key.threshold_days)
    return claim


def _finish(ledger: AlertLedger, token: str, state: DeliveryState, error: Optional[str], label: str,
            errors: Optional[List[str]]) -> None:
    """Record an outcome. A failure here is not a failed send: the claim stays, so the message is not sent again."""
    try:
        ledger.finish(token, state, error)
    except Exception:  # noqa: BLE001 - whatever the store raised, the other recipients are still served
        logger.exception("alert_outcome_not_recorded state=%s", state.value)
        if errors is not None:
            errors.append(f"{label}: esito dell'invio non registrato; il messaggio non verrà ripetuto.")


def dispatch_alerts(
    today: Optional[date] = None,
    dry_run: bool = False,
    errors: Optional[List[str]] = None,
    *,
    deadlines: Sequence[Mapping[str, Any]],
    recipients: Sequence[Mapping[str, Any]],
    ledger: AlertLedger,
) -> Dict[str, int]:
    """
    Scan the deadlines and distribute the alerts to the recipients. Returns the counts of sent, simulated, skipped and
    failed messages. `errors` (optional list) receives one readable line per failed send, so a caller can show WHY
    something failed. The inputs are those of one tenant (see `check_dispatch_readiness`).
    """
    alerts = scan_deadlines([dict(d) for d in deadlines], today=today)

    recipients_email = _of_channel(recipients, "email")
    recipients_sms = _of_channel(recipients, "sms")

    email_client = SmtpEmailNotifier()
    sms_client = TwilioSmsNotifier()

    stats = {"sent_email": 0, "sent_sms": 0, "skipped": 0, "failed": 0, "simulated": 0}
    unknown: List[AlertKey] = []

    # what can really go out is recorded before the first message leaves; a dry or simulated run records nothing
    if not dry_run:
        due = [_key(a, "email", r["address"]) for r in recipients_email for a in alerts if email_client.configured]
        due += [_key(a, "sms", r["address"]) for r in recipients_sms for a in alerts if sms_client.configured]
        if due:
            ledger.enqueue(due)

    # 1. email: one digest per recipient
    for rec in recipients_email:
        addr = rec["address"]
        keys = [_key(a, "email", addr) for a in alerts]
        closed = ledger.unavailable(keys) if keys else {}
        pending_alerts = [a for a, k in zip(alerts, keys) if k not in closed]

        if dry_run or not email_client.configured:
            if not pending_alerts:
                stats["skipped"] += len(alerts)
            elif dry_run:
                logger.info("dry_run channel=email to=%s subject=%r\n%s", addr, _subject(pending_alerts),
                            build_email_digest(pending_alerts))
                stats["sent_email"] += len(pending_alerts)
            else:                       # an unconfigured SMTP client is only counted as simulated: it never logs `sent`
                stats["simulated"] += len(pending_alerts)
            continue

        unknown.extend(k for k, state in closed.items() if state is DeliveryState.UNKNOWN)
        # a delivery that another run holds is asked for too: that is how an abandoned claim becomes `unknown`
        wanted = [k for k in keys if closed.get(k) not in (DeliveryState.SENT, DeliveryState.UNKNOWN)]
        claim = _claim(ledger, wanted) if wanted else None
        claimed = set(claim.claimed) if claim else set()
        unknown.extend(claim.abandoned if claim else ())
        sending = [a for a, k in zip(alerts, keys) if k in claimed]
        if claim is None or not sending:
            stats["skipped"] += len(alerts)
            continue
        stats["skipped"] += sum(1 for k in keys if k not in closed and k not in claimed)   # just taken by another run

        try:
            email_client.send(addr, _subject(sending), build_email_digest(sending))
        except Exception as e:
            stats["failed"] += len(sending)
            if errors is not None:
                errors.append(f"Email a {addr}: {_reason(e)}")
            _finish(ledger, claim.token, DeliveryState.FAILED, _reason(e), f"Email a {addr}", errors)
        else:
            stats["sent_email"] += len(sending)
            _finish(ledger, claim.token, DeliveryState.SENT, None, f"Email a {addr}", errors)

    # 2. SMS: one message per alert
    for rec in recipients_sms:
        addr = rec["address"]
        keys = [_key(a, "sms", addr) for a in alerts]
        closed = ledger.unavailable(keys) if keys else {}
        for a, key in zip(alerts, keys):
            state = closed.get(key)
            if state is DeliveryState.SENT:
                continue
            msg_txt = f"Avviso: {a.description} scade il {a.due_date} ({a.days_left} gg rimasti)."
            if dry_run or not sms_client.configured:
                if state is not None:
                    continue
                if dry_run:
                    logger.info("dry_run channel=sms to=%s message=%s", addr, msg_txt)
                    stats["sent_sms"] += 1
                else:                                           # an unconfigured Twilio client never logs `sent`
                    stats["simulated"] += 1
                continue

            if state is DeliveryState.UNKNOWN:
                unknown.append(key)
                stats["skipped"] += 1
                continue
            claim = _claim(ledger, [key])
            unknown.extend(claim.abandoned)
            if not claim.claimed:
                stats["skipped"] += 1
                continue

            try:
                sms_client.send(addr, "ALLERTA SCADENZA", msg_txt)
            except Exception as e:
                stats["failed"] += 1
                if errors is not None:
                    errors.append(f"SMS a {addr}: {_reason(e)}")
                _finish(ledger, claim.token, DeliveryState.FAILED, _reason(e), f"SMS a {addr}", errors)
            else:
                stats["sent_sms"] += 1
                _finish(ledger, claim.token, DeliveryState.SENT, None, f"SMS a {addr}", errors)

    if unknown:
        logger.warning("alert_deliveries_unknown count=%d: their outcome was never recorded and they are not sent "
                       "again; check with the recipients", len(unknown))
    return stats
