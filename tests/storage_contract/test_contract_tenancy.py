"""ADR-012 on every backend and every repository method: a blank tenant raises, `None` is the default tenant, and a
row of another tenant is "not found" and never changed."""
import inspect
from types import SimpleNamespace

import pytest

from app.domain.alerts import AlertKey, DeliveryState
from app.domain.jobs import JobStatus
from app.storage import protocols
from app.storage.errors import DeadlineIdConflict, DocumentIdConflict, NotFound
from app.storage.protocols import ResultWrite
from contract_support import edit, result

REPOSITORIES = {"documents": protocols.DocumentRepository, "extractions": protocols.ExtractionRepository,
                "reviews": protocols.ReviewRepository, "deadlines": protocols.DeadlineRepository,
                "jobs": protocols.JobRepository, "users": protocols.UserDirectory,
                "profiles": protocols.ProfileRepository, "conversations": protocols.ConversationRepository,
                "recipients": protocols.RecipientRepository, "alert_log": protocols.AlertLogRepository,
                "outbox": protocols.AlertOutboxRepository,
                "kpis": protocols.KpiSnapshotRepository, "privacy": protocols.PrivacyRepository,
                "usage": protocols.ModelUsageRepository}
SENT = ("2027-01-31", 30, "email", "a@b.it")          # the logged key of the seeded deadline


def _claimed_key(s):
    """The seeded delivery that is still claimed (another recipient than the logged one)."""
    return AlertKey(s.deadline_id, "2027-01-31", 30, "email", "c@d.it")


def _upsert(r, s, t):
    return r.deadlines.upsert(s.deadline_id, "m", "s", "f", "d", "2027-01-31", [30], source_document_id=s.doc,
                              tenant_id=t)


def _foreign_add(r, s, t):
    r.users.ensure(s.user, tenant_id=t)              # the user may exist here too; the document id is still taken
    return r.documents.add(s.user, "altro.pdf", document_id=s.doc, tenant_id=t)


def _foreign_conversation(r, s, t):
    r.users.ensure(s.user, tenant_id=t)              # the user may exist here too; the result is this tenant's own row
    return r.conversations.create(s.user, tenant_id=t)


def _stale(r, s, t):
    return r.jobs.fail_if_stale(s.job, status=JobStatus.QUEUED, older_than_seconds=0, error_code="expired",
                                error_message="m", tenant_id=t)


#: method -> (call, what another tenant must get: an exception type, a value, or a predicate)
CALLS = {
    "users.create": (lambda r, s, t: r.users.create(tenant_id=t), lambda got: isinstance(got, str)),
    "users.ensure": (lambda r, s, t: r.users.ensure(s.user, tenant_id=t), None),
    "documents.add": (_foreign_add, DocumentIdConflict),
    "documents.get": (lambda r, s, t: r.documents.get(s.doc, tenant_id=t), None),
    "documents.list_documents": (lambda r, s, t: r.documents.list_documents(tenant_id=t), []),
    "documents.mark_removed": (lambda r, s, t: r.documents.mark_removed(s.doc, tenant_id=t), NotFound),
    "documents.save_pages": (lambda r, s, t: r.documents.save_pages(s.doc, [{"page_number": 1, "text": "x"}],
                                                                    tenant_id=t), NotFound),
    "documents.get_pages": (lambda r, s, t: r.documents.get_pages(s.doc, tenant_id=t), ()),
    "extractions.save_result": (lambda r, s, t: r.extractions.save_result(s.doc, result(s.doc), tenant_id=t), NotFound),
    "extractions.load_result": (lambda r, s, t: r.extractions.load_result(s.doc, "schema_x", tenant_id=t), None),
    "extractions.list_schemas": (lambda r, s, t: r.extractions.list_schemas(s.doc, tenant_id=t), []),
    "extractions.delete_for_document": (lambda r, s, t: r.extractions.delete_for_document(s.doc, tenant_id=t), 0),
    "extractions.replace_results": (lambda r, s, t: r.extractions.replace_results(
        [ResultWrite(s.doc, result(s.doc, "p1-r2"), result(s.doc))], tenant_id=t), NotFound),
    "reviews.record_edits": (lambda r, s, t: r.reviews.record_edits(s.doc, [edit()], reviewer_id="rev", tenant_id=t),
                             NotFound),
    "reviews.list_events": (lambda r, s, t: r.reviews.list_events(s.doc, tenant_id=t), []),
    "deadlines.upsert": (_upsert, DeadlineIdConflict),
    "deadlines.sync_documents": (lambda r, s, t: r.deadlines.sync_documents(
        [], expected={s.doc: {"schema_x": result(s.doc)}}, tenant_id=t), NotFound),
    "deadlines.list_active": (lambda r, s, t: r.deadlines.list_active(tenant_id=t), []),
    "deadlines.deactivate_for_document": (lambda r, s, t: r.deadlines.deactivate_for_document(s.doc, tenant_id=t), 0),
    "deadlines.deactivate_missing": (lambda r, s, t: r.deadlines.deactivate_missing([], [s.doc], tenant_id=t), 0),
    "deadlines.deactivate_all": (lambda r, s, t: r.deadlines.deactivate_all(tenant_id=t), 0),
    # the one deliberate cross-tenant answer: how many active deadlines the caller does not see, and nothing else
    "deadlines.count_active_other_tenants": (
        lambda r, s, t: r.deadlines.count_active_other_tenants(tenant_id=t), 1),
    "jobs.create": (lambda r, s, t: r.jobs.create("kind", "rev", {}, tenant_id=t),
                    lambda got: got.status is JobStatus.QUEUED),
    "jobs.get": (lambda r, s, t: r.jobs.get(s.job, tenant_id=t), None),
    "jobs.list_jobs": (lambda r, s, t: r.jobs.list_jobs(tenant_id=t), []),
    "jobs.claim_running": (lambda r, s, t: r.jobs.claim_running(s.job, tenant_id=t), False),
    "jobs.update_progress": (lambda r, s, t: r.jobs.update_progress(s.job, 1, 2, tenant_id=t), False),
    "jobs.mark_succeeded": (lambda r, s, t: r.jobs.mark_succeeded(s.job, {}, tenant_id=t), False),
    "jobs.mark_failed": (lambda r, s, t: r.jobs.mark_failed(s.job, "c", "m", tenant_id=t), False),
    "jobs.fail_if_stale": (_stale, False),
    # writing "the profile" as another tenant creates that tenant's own row and leaves this one unchanged
    "profiles.get": (lambda r, s, t: r.profiles.get(tenant_id=t), None),
    "profiles.save": (lambda r, s, t: r.profiles.save("Altra", tenant_id=t), lambda got: got.tenant_id == "b"
                      and got.company_name == "Altra"),
    "conversations.create": (_foreign_conversation, lambda got: got.tenant_id == "b"),
    "conversations.get": (lambda r, s, t: r.conversations.get(s.conversation, tenant_id=t), None),
    "conversations.add_messages": (
        lambda r, s, t: r.conversations.add_messages(s.conversation, [("user", "x")], tenant_id=t), NotFound),
    "conversations.list_messages": (lambda r, s, t: r.conversations.list_messages(s.conversation, tenant_id=t), []),
    "recipients.add": (lambda r, s, t: r.recipients.add("email", "a@b.it", tenant_id=t),
                       lambda got: got.tenant_id == "b"),
    "recipients.list_active": (lambda r, s, t: r.recipients.list_active(tenant_id=t), []),
    "recipients.deactivate": (lambda r, s, t: r.recipients.deactivate(s.recipient, tenant_id=t), False),
    "recipients.deactivate_all": (lambda r, s, t: r.recipients.deactivate_all(tenant_id=t), 0),
    "alert_log.was_sent": (lambda r, s, t: r.alert_log.was_sent(s.deadline_id, *SENT, tenant_id=t), False),
    # a failed attempt: a second `sent` of the same key would be refused
    "alert_log.record": (lambda r, s, t: r.alert_log.record(s.deadline_id, *SENT, "failed", tenant_id=t), None),
    # another tenant queues and claims its own delivery of the same key; this tenant's rows stay as they are
    "outbox.enqueue": (lambda r, s, t: r.outbox.enqueue([_claimed_key(s)], tenant_id=t), 1),
    "outbox.unavailable": (lambda r, s, t: r.outbox.unavailable([_claimed_key(s)], tenant_id=t), {}),
    "outbox.claim": (lambda r, s, t: r.outbox.claim([_claimed_key(s)], stale_after_seconds=900, tenant_id=t),
                     lambda got: got.claimed != () and got.abandoned == ()),
    "outbox.finish": (lambda r, s, t: r.outbox.finish(s.claim, DeliveryState.SENT, tenant_id=t), 0),
    # observing "the figures" as another tenant writes that tenant's own month and leaves this one unchanged
    "kpis.record": (lambda r, s, t: r.kpis.record("2026-11-30", active=9, overdue=9, due_soon=0, tenant_id=t), None),
    "kpis.get": (lambda r, s, t: r.kpis.get("2026-11", tenant_id=t), None),
    # model usage (ADR 0021): another tenant counts on its own counter, and never reads or lowers this one
    "usage.reserve": (lambda r, s, t: r.usage.reserve("2026-11", "extraction", 1, limit=10, tenant_id=t), True),
    "usage.release": (lambda r, s, t: r.usage.release("2026-11", "extraction", 3, tenant_id=t), None),
    "usage.used": (lambda r, s, t: r.usage.used("2026-11", "extraction", tenant_id=t), 0),
    # personal data (ADR 0020): another tenant's subject is unknown, never exported and never erased
    "privacy.user_footprint": (lambda r, s, t: r.privacy.user_footprint(s.user, tenant_id=t),
                               lambda got: got.is_empty()),
    "privacy.recipient_footprint": (lambda r, s, t: r.privacy.recipient_footprint("email", "a@b.it", tenant_id=t),
                                    lambda got: got.is_empty()),
    "privacy.erase_user": (lambda r, s, t: r.privacy.erase_user(s.user, alias_for=lambda i: "erased:x",
                                                                requested_by="admin", tenant_id=t), NotFound),
    "privacy.erase_recipient": (lambda r, s, t: r.privacy.erase_recipient(
        "email", "a@b.it", alias_for=lambda i: f"erased:{i}", requested_by="admin", tenant_id=t), NotFound),
    "privacy.list_ledger": (lambda r, s, t: r.privacy.list_ledger(tenant_id=t), []),
    "privacy.erased_users": (lambda r, s, t: r.privacy.erased_users(tenant_id=t), {}),
}


def _seed(backend, tenant):
    r = backend.repos
    user = backend.user(tenant)
    doc = r.documents.add(user, "doc.pdf", tenant_id=tenant).document_id
    r.documents.save_pages(doc, [{"page_number": 1, "text": "testo"}], tenant_id=tenant)
    r.extractions.save_result(doc, result(doc), tenant_id=tenant)
    r.reviews.record_edits(doc, [edit()], reviewer_id="rev", tenant_id=tenant)
    r.deadlines.upsert(f"dl-{doc}", "m", "s", "f", "d", "2027-01-31", [30], source_document_id=doc, tenant_id=tenant)
    job = r.jobs.create("kind", "rev", {}, tenant_id=tenant).job_id
    r.profiles.save("Azienda", tenant_id=tenant)
    conversation = r.conversations.create(user, tenant_id=tenant).conversation_id
    r.conversations.add_messages(conversation, [("user", "domanda")], tenant_id=tenant)
    recipient = r.recipients.add("email", "a@b.it", tenant_id=tenant).recipient_id
    r.alert_log.record(f"dl-{doc}", *SENT, "sent", tenant_id=tenant)
    r.kpis.record("2026-11-15", active=1, overdue=0, due_soon=1, tenant_id=tenant)
    r.usage.reserve("2026-11", "extraction", 3, limit=None, tenant_id=tenant)
    seeded = SimpleNamespace(user=user, doc=doc, deadline_id=f"dl-{doc}", job=job, conversation=conversation,
                             recipient=recipient)
    seeded.claim = r.outbox.claim([_claimed_key(seeded)], stale_after_seconds=900, tenant_id=tenant).token
    return seeded


def _snapshot(backend, s, tenant):
    r = backend.repos
    return (r.documents.get(s.doc, tenant_id=tenant), r.documents.get_pages(s.doc, tenant_id=tenant),
            r.extractions.load_result(s.doc, "schema_x", tenant_id=tenant), r.reviews.list_events(s.doc, tenant_id=tenant),
            r.deadlines.list_active(tenant_id=tenant), r.jobs.get(s.job, tenant_id=tenant), r.profiles.get(tenant_id=tenant),
            r.conversations.list_messages(s.conversation, tenant_id=tenant), r.recipients.list_active(tenant_id=tenant),
            r.alert_log.was_sent(s.deadline_id, *SENT, tenant_id=tenant),
            r.outbox.unavailable([_claimed_key(s)], tenant_id=tenant), r.kpis.get("2026-11", tenant_id=tenant),
            r.usage.used("2026-11", "extraction", tenant_id=tenant))


@pytest.mark.offline
def test_the_call_table_covers_every_protocol_method():
    declared = {f"{prefix}.{name}" for prefix, proto in REPOSITORIES.items()
                for name, _ in inspect.getmembers(proto, inspect.isfunction) if not name.startswith("_")}
    assert declared == set(CALLS)


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(CALLS))
def test_blank_tenant_raises_on_every_method(backend, method):
    s = _seed(backend, "a")
    for blank in ("", "   "):
        with pytest.raises(ValueError, match="tenant_id"):
            CALLS[method][0](backend.repos, s, blank)


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(CALLS))
def test_none_tenant_resolves_to_the_default_tenant_on_every_method(backend, method, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "casa")
    s = _seed(backend, "casa")
    call = CALLS[method][0]
    if method == "documents.add":
        assert backend.repos.documents.add(s.user, "n.pdf").tenant_id == "casa"
        return
    got = call(backend.repos, s, None)
    if method in ("documents.get", "extractions.load_result", "jobs.get", "profiles.get", "conversations.get",
                  "kpis.get"):
        assert got is not None
    if method.endswith(("list_documents", "get_pages", "list_schemas", "list_events", "list_active", "list_jobs",
                        "list_messages")):
        assert got
    if method in ("jobs.claim_running", "jobs.mark_failed", "alert_log.was_sent", "recipients.deactivate"):
        assert got is True


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(CALLS))
def test_another_tenants_row_is_not_found_on_every_method(backend, method):
    s = _seed(backend, "a")
    before = _snapshot(backend, s, "a")
    call, expected = CALLS[method]
    backend.clock.advance(60)
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            call(backend.repos, s, "b")
    elif callable(expected):
        assert expected(call(backend.repos, s, "b"))
    else:
        assert call(backend.repos, s, "b") == expected
    assert _snapshot(backend, s, "a") == before
