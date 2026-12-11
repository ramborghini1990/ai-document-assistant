"""Shared builders for the personal data tests (ADR 0020). Work on any `Repositories`, SQLite or PostgreSQL."""
from datetime import datetime, timezone

from app.domain.alerts import AlertKey
from app.domain.models import FieldStatus, FieldValue
from app.storage.protocols import ReviewEdit

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)
KEY = b"privacy-test-key-with-at-least-32-bytes!!"


def alias_for(name="erased:test"):
    """An `alias_for` callable that ignores the ledger id (user erasure) or appends it (recipient erasure)."""
    return lambda ledger_id: name


def nonce_alias(ledger_id):
    return f"erased:{ledger_id}"


def seed_user(repos, tenant="a", user="ana", *, documents=1, messages=2, events=1, jobs=1):
    """A user with documents, one conversation, review events and terminal jobs. Returns the ids created."""
    repos.users.ensure(user, tenant_id=tenant)
    docs = [repos.documents.add(user, f"{user}-{n}.pdf", tenant_id=tenant).document_id for n in range(documents)]
    conversation = repos.conversations.create(user, tenant_id=tenant).conversation_id
    if messages:
        repos.conversations.add_messages(
            conversation, [("user" if n % 2 == 0 else "assistant", f"testo {n} di {user}") for n in range(messages)],
            tenant_id=tenant)
    if events and docs:
        repos.reviews.record_edits(
            docs[0], [ReviewEdit("schema_x", f"campo{n}", FieldValue("v", "v", FieldStatus.EDITED))
                      for n in range(events)], reviewer_id=user, tenant_id=tenant)
    job_ids = []
    for _ in range(jobs):
        job = repos.jobs.create("kind", user, {"document_ids": docs}, tenant_id=tenant)
        repos.jobs.claim_running(job.job_id, tenant_id=tenant)
        repos.jobs.mark_succeeded(job.job_id, {"ok": True}, tenant_id=tenant)
        job_ids.append(job.job_id)
    return {"documents": docs, "conversation": conversation, "jobs": job_ids}


def seed_recipient(repos, tenant="a", channel="email", address="mario@example.org", *, sent=1, pending=1):
    """A recipient with `sent` alerts delivered (logged and finished) and `pending` queued ones."""
    repos.recipients.add(channel, address, tenant_id=tenant)
    keys = [AlertKey(f"dl-{n}", "2027-01-31", 30, channel, address) for n in range(sent + pending)]
    done, waiting = keys[:sent], keys[sent:]
    from app.domain.alerts import DeliveryState
    if done:
        claim = repos.outbox.claim(done, stale_after_seconds=900, tenant_id=tenant)
        repos.outbox.finish(claim.token, DeliveryState.SENT, tenant_id=tenant)
    if waiting:
        repos.outbox.enqueue(waiting, tenant_id=tenant)
    return keys


def reviewers(repos, document_id, tenant="a"):
    return [(e.event_id, e.reviewer_id, e.reviewed_at) for e in repos.reviews.list_events(document_id, tenant_id=tenant)]
