"""`PrivacyRepository` (ADR 0020) on every backend: the same export, the same erasure, the same refusals, and an audit
trail that no erasure touches."""
import pytest

from app.domain.alerts import AlertKey, DeliveryState
from app.storage.errors import ErasureBlocked, NotFound
from contract_support import edit


def _alias(ledger_id):
    return f"erased:{ledger_id}"


def _seed_user(backend, tenant="a", jobs=1):
    r = backend.repos
    user = backend.user(tenant)
    doc = r.documents.add(user, "doc.pdf", tenant_id=tenant).document_id
    conversation = r.conversations.create(user, tenant_id=tenant).conversation_id
    r.conversations.add_messages(conversation, [("user", "domanda"), ("assistant", "risposta è")], tenant_id=tenant)
    r.reviews.record_edits(doc, [edit()], reviewer_id=user, tenant_id=tenant)
    for _ in range(jobs):
        job = r.jobs.create("kind", user, {}, tenant_id=tenant).job_id
        r.jobs.claim_running(job, tenant_id=tenant)
        r.jobs.mark_succeeded(job, {}, tenant_id=tenant)
    return user, doc, conversation


def _events(backend):
    return backend.sql("SELECT id, tenant_id, reviewer_id, old_json, new_json, reason FROM review_events ORDER BY id")


@pytest.mark.offline
def test_the_export_of_a_user_lists_every_source_in_this_tenant_only(backend):
    user, doc, conversation = _seed_user(backend, "a")
    _seed_user(backend, "b")
    sections = backend.repos.privacy.user_footprint(user, tenant_id="a").sections
    assert [r["id"] for r in sections["documents"]] == [doc]
    assert [r["id"] for r in sections["conversations"]] == [conversation]
    assert [r["content"][:7] for r in sections["messages"]] == ["domanda", "rispost"]
    assert len(sections["review_events"]) == 1 and len(sections["jobs"]) == 1
    assert backend.repos.privacy.user_footprint(user, tenant_id="b").is_empty()


@pytest.mark.offline
def test_erase_user_replaces_the_user_and_deletes_the_conversations(backend):
    user, doc, conversation = _seed_user(backend, "a")
    other, other_doc, other_conversation = _seed_user(backend, "a")
    entry = backend.repos.privacy.erase_user(user, alias_for=lambda i: "erased:ana", requested_by="admin",
                                             tenant_id="a")
    assert entry.subject_kind == "user" and entry.alias == "erased:ana"
    assert entry.counts == {"conversations": 1, "messages": 2, "documents": 1, "jobs": 1, "users": 1,
                            "retained_review_events": 1}
    assert backend.repos.documents.get(doc, tenant_id="a").user_id == "erased:ana"
    assert backend.repos.conversations.get(conversation, tenant_id="a") is None
    assert backend.repos.conversations.list_messages(conversation, tenant_id="a") == []
    assert backend.repos.conversations.get(other_conversation, tenant_id="a") is not None      # a bystander is untouched
    assert backend.repos.documents.get(other_doc, tenant_id="a").user_id == other
    assert backend.repos.privacy.user_footprint(user, tenant_id="a").sections["documents"] == ()


@pytest.mark.offline
def test_erase_user_never_touches_the_audit_trail(backend):
    user, doc, _ = _seed_user(backend, "a")
    before = _events(backend)
    backend.repos.privacy.erase_user(user, alias_for=lambda i: "erased:ana", requested_by="admin", tenant_id="a")
    assert _events(backend) == before and before[0]["reviewer_id"] == user
    for attack in backend.append_only_attacks:
        with pytest.raises(backend.database_error):
            backend.sql(attack)
    assert _events(backend) == before


@pytest.mark.offline
def test_erase_user_in_one_tenant_leaves_the_same_subject_in_another_intact(backend):
    r = backend.repos
    user_a = backend.user("a")
    r.users.ensure(user_a, tenant_id="b")                           # the same subject string, a second tenant
    for tenant in ("a", "b"):
        r.documents.add(user_a, f"{tenant}.pdf", tenant_id=tenant)
        r.conversations.create(user_a, tenant_id=tenant)
    r.privacy.erase_user(user_a, alias_for=lambda i: "erased:ana", requested_by="admin", tenant_id="a")
    assert r.privacy.user_footprint(user_a, tenant_id="a").sections["documents"] == ()
    assert [d["filename"] for d in r.privacy.user_footprint(user_a, tenant_id="b").sections["documents"]] == ["b.pdf"]
    assert len(r.privacy.user_footprint(user_a, tenant_id="b").sections["conversations"]) == 1


@pytest.mark.offline
def test_erase_user_refuses_while_a_job_is_queued_or_running_and_changes_nothing(backend):
    user, doc, conversation = _seed_user(backend, "a", jobs=0)
    job = backend.repos.jobs.create("kind", user, {}, tenant_id="a").job_id
    for _ in range(2):
        with pytest.raises(ErasureBlocked):
            backend.repos.privacy.erase_user(user, alias_for=lambda i: "erased:x", requested_by="admin", tenant_id="a")
        backend.repos.jobs.claim_running(job, tenant_id="a")        # the second round: now `running`
    assert backend.repos.conversations.get(conversation, tenant_id="a") is not None
    assert backend.repos.documents.get(doc, tenant_id="a").user_id == user
    assert backend.repos.privacy.list_ledger(tenant_id="a") == []


@pytest.mark.offline
def test_erase_user_is_all_or_nothing_when_the_alias_is_unusable(backend):
    user, doc, conversation = _seed_user(backend, "a")
    with pytest.raises(ValueError):
        backend.repos.privacy.erase_user(user, alias_for=lambda i: "  ", requested_by="admin", tenant_id="a")
    assert backend.repos.conversations.get(conversation, tenant_id="a") is not None
    assert backend.repos.documents.get(doc, tenant_id="a").user_id == user
    assert backend.repos.privacy.list_ledger(tenant_id="a") == []


def _erase(backend, subject, tenant):
    return backend.repos.privacy.erase_user(subject, alias_for=_alias, requested_by="admin", tenant_id=tenant)


@pytest.mark.offline
def test_erase_user_not_found_message_never_echoes_the_subject_or_the_tenant(backend):
    email = "ana.rossi@azienda.example"
    stranger, _, _ = _seed_user(backend, "tenant-beta")             # a subject that exists, in another tenant
    messages = []
    for subject in (email, stranger):
        with pytest.raises(NotFound) as caught:
            _erase(backend, subject, "tenant-alfa")
        messages.append(str(caught.value))
    assert messages[0] == messages[1]                               # unknown and foreign are the same answer
    assert not any(secret in messages[0] for secret in (email, stranger, "tenant-alfa", "tenant-beta"))
    assert backend.repos.privacy.list_ledger(tenant_id="tenant-alfa") == []


@pytest.mark.offline
def test_a_user_row_without_any_other_activity_is_found_only_where_users_have_a_tenant(backend):
    """PostgreSQL scopes `users` by tenant, so a bare row is a subject; SQLite's legacy `users` table has no tenant, so a
    bare row is nobody's (ADR 0020). The same call, the documented difference."""
    r = backend.repos
    user = backend.user("a")                                        # a `users` row and nothing else
    if not backend.users_are_tenant_scoped:
        assert r.privacy.user_footprint(user, tenant_id="a").is_empty()
        with pytest.raises(NotFound):
            _erase(backend, user, "a")
        assert [x["id"] for x in backend.sql("SELECT id FROM users WHERE id = ?", (user,))] == [user]
        assert r.privacy.list_ledger(tenant_id="a") == []
        return
    r.users.ensure(user, tenant_id="b")                             # the same subject string in a second tenant
    assert not r.privacy.user_footprint(user, tenant_id="a").is_empty()
    entry = _erase(backend, user, "a")
    assert entry.counts == {"conversations": 0, "messages": 0, "documents": 0, "jobs": 0, "users": 1,
                            "retained_review_events": 0}
    assert backend.sql("SELECT tenant_id FROM users WHERE id = ?", (user,)) == [{"tenant_id": "b"}]
    assert not r.privacy.user_footprint(user, tenant_id="b").is_empty()          # the other tenant is untouched
    with pytest.raises(NotFound):                                   # and a second erasure finds nothing
        _erase(backend, user, "a")


@pytest.mark.offline
def test_a_user_row_of_another_tenant_is_not_found_and_stays(backend):
    user = backend.user("a")
    with pytest.raises(NotFound):
        _erase(backend, user, "b")
    assert [x["id"] for x in backend.sql("SELECT id FROM users WHERE id = ?", (user,))] == [user]
    assert backend.repos.privacy.list_ledger(tenant_id="b") == []


@pytest.mark.offline
def test_erase_recipient_drops_pending_and_aliases_what_stays(backend):
    r = backend.repos
    r.recipients.add("email", "mario@example.org", tenant_id="a")
    r.recipients.add("email", "altro@example.org", tenant_id="a")
    sent = AlertKey("dl-1", "2027-01-31", 30, "email", "mario@example.org")
    waiting = AlertKey("dl-2", "2027-01-31", 30, "email", "mario@example.org")
    claim = r.outbox.claim([sent], stale_after_seconds=900, tenant_id="a")
    r.outbox.finish(claim.token, DeliveryState.SENT, tenant_id="a")
    r.outbox.enqueue([waiting], tenant_id="a")
    entry = r.privacy.erase_recipient("email", "mario@example.org", alias_for=_alias, requested_by="admin",
                                      tenant_id="a")
    assert entry.counts == {"recipients": 1, "alert_log": 1, "outbox_aliased": 1, "outbox_dropped": 1}
    assert [x.address for x in r.recipients.list_active(tenant_id="a")] == ["altro@example.org"]
    rows_ = backend.sql("SELECT recipient FROM alert_log UNION ALL SELECT recipient FROM alert_outbox")
    assert {x["recipient"] for x in rows_} == {entry.alias}
    assert not r.alert_log.was_sent("dl-1", "2027-01-31", 30, "email", "mario@example.org", tenant_id="a")


@pytest.mark.offline
def test_erase_recipient_refuses_while_an_alert_is_being_sent(backend):
    r = backend.repos
    r.recipients.add("email", "mario@example.org", tenant_id="a")
    r.outbox.claim([AlertKey("dl-1", "2027-01-31", 30, "email", "mario@example.org")], stale_after_seconds=900,
                   tenant_id="a")
    with pytest.raises(ErasureBlocked):
        r.privacy.erase_recipient("email", "mario@example.org", alias_for=_alias, requested_by="admin", tenant_id="a")
    assert len(r.recipients.list_active(tenant_id="a")) == 1 and r.privacy.list_ledger(tenant_id="a") == []


@pytest.mark.offline
def test_erase_recipient_of_another_tenant_is_not_found(backend):
    backend.repos.recipients.add("email", "mario@example.org", tenant_id="a")
    with pytest.raises(NotFound):
        backend.repos.privacy.erase_recipient("email", "mario@example.org", alias_for=_alias, requested_by="admin",
                                              tenant_id="b")
    assert len(backend.repos.recipients.list_active(tenant_id="a")) == 1


@pytest.mark.offline
def test_the_ledger_is_append_only_tenant_scoped_and_holds_no_raw_subject(backend):
    user, _, _ = _seed_user(backend, "a")
    backend.repos.privacy.erase_user(user, alias_for=lambda i: "erased:ana", requested_by="admin", tenant_id="a")
    assert [e.alias for e in backend.repos.privacy.list_ledger(tenant_id="a")] == ["erased:ana"]
    assert backend.repos.privacy.list_ledger(tenant_id="b") == []
    stored = " ".join(str(v) for row in backend.sql("SELECT * FROM erasure_ledger") for v in row.values())
    assert user not in stored
    for attack in ("UPDATE erasure_ledger SET alias = 'x'", "DELETE FROM erasure_ledger"):
        with pytest.raises(backend.database_error):
            backend.sql(attack)
    assert backend.repos.privacy.erased_users(tenant_id="a") == {
        "erased:ana": backend.repos.privacy.list_ledger(tenant_id="a")[0].erased_at}


@pytest.mark.offline
def test_removing_a_document_redacts_the_description_of_its_deadlines_only(backend):
    from app.domain.privacy import REDACTED_DESCRIPTION

    r = backend.repos
    user = backend.user("a")
    gone, kept = (r.documents.add(user, name, tenant_id="a").document_id for name in ("gone.pdf", "kept.pdf"))
    for document, name in ((gone, "g"), (kept, "k")):
        r.deadlines.upsert(f"dl-{name}", "m", "s", "f", "Mario Rossi - corso sicurezza", "2027-01-31", [30],
                           source_document_id=document, tenant_id="a")
    r.alert_log.record("dl-g", "2027-01-31", 30, "email", "a@b.it", "sent", tenant_id="a")
    r.documents.mark_removed(gone, tenant_id="a")
    found = {row["id"]: row for row in backend.sql("SELECT id, description, active FROM deadlines")}
    assert found["dl-g"]["description"] == REDACTED_DESCRIPTION and not found["dl-g"]["active"]
    assert found["dl-k"]["description"] == "Mario Rossi - corso sicurezza" and found["dl-k"]["active"]
    assert r.alert_log.was_sent("dl-g", "2027-01-31", 30, "email", "a@b.it", tenant_id="a")
