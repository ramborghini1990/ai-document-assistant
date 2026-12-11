"""Personal data export, erasure and masking (ADR 0020), through the service and the real SQLite repositories."""
import dataclasses
import logging

import pytest

from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.domain.privacy import RETAINED, RETENTION_NOTICE, SubjectKind, subject_alias
from app.services import privacy, review
from app.services.errors import ErasureBlocked, ErasureNotConfigured, NoDocuments, NotFound
from app.storage.connection import connection
from app.storage.protocols import ReviewEdit
from privacy_support import KEY, seed_recipient, seed_user

TENANT = "default"


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("ERASURE_KEY", KEY.decode())


@pytest.fixture
def admin(ctx):
    return dataclasses.replace(ctx, reviewer_id="admin")


def _rows(sql, *params):
    with connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _alias(subject, kind=SubjectKind.USER, tenant=TENANT):
    return subject_alias(KEY, tenant, kind, subject)


# ----------------------------------------------------------------------------- export
@pytest.mark.offline
def test_export_user_contains_documents_conversations_events_and_jobs(admin):
    seed_user(admin.repos, TENANT, "ana", documents=2, messages=2, events=1, jobs=1)
    export = privacy.export_subject(admin, "user", "ana")
    assert export.kind == "user" and export.candidates == ()
    assert {n: len(rows) for n, rows in export.sections.items() if rows} == {
        "documents": 2, "conversations": 1, "messages": 2, "review_events": 1, "jobs": 1}


@pytest.mark.offline
def test_export_recipient_contains_the_log_and_outbox_rows(admin):
    seed_recipient(admin.repos, TENANT, sent=1, pending=1)
    export = privacy.export_subject(admin, "recipient", "mario@example.org", channel="email")
    assert {n: len(r) for n, r in export.sections.items()} == {"alert_recipients": 1, "alert_log": 1, "alert_outbox": 2}


@pytest.mark.offline
def test_export_changes_no_state(admin):
    seed_user(admin.repos, TENANT, "ana")
    before = {t: _rows(f"SELECT * FROM {t}") for t in ("documents", "conversations", "messages", "jobs",
                                                          "review_events", "erasure_ledger")}
    privacy.export_subject(admin, "user", "ana")
    assert {t: _rows(f"SELECT * FROM {t}") for t in before} == before


@pytest.mark.offline
@pytest.mark.parametrize("kind,subject,channel", [("user", "ghost", None), ("recipient", "x@y.it", "email")])
def test_export_of_an_unknown_subject_is_not_found(admin, kind, subject, channel):
    with pytest.raises(NotFound):
        privacy.export_subject(admin, kind, subject, channel=channel)


@pytest.mark.offline
def test_export_never_reaches_another_tenant(admin, other_tenant):
    seed_user(admin.repos, TENANT, "ana")
    with pytest.raises(NotFound):
        privacy.export_subject(other_tenant, "user", "ana")


@pytest.mark.offline
@pytest.mark.parametrize("call", [
    lambda c: privacy.export_subject(c, "user", " "), lambda c: privacy.export_subject(c, "company", "x"),
    lambda c: privacy.export_subject(c, "recipient", "a@b.it"),                  # a recipient needs its channel
    lambda c: privacy.export_subject(c, "text", "Mario", document_ids=None),     # a text search needs a scope
    lambda c: privacy.export_subject(c, "text", "ab", document_ids=["x"]),       # too short to mean anything
])
def test_export_refuses_what_it_would_have_to_guess(admin, call):
    with pytest.raises(ValueError):
        call(admin)


# ----------------------------------------------------------------------------- candidate search
def _person_document(ctx, upload, name="corso.pdf", person="Mario Rossi"):
    document = upload(name, f"Attestato di {person} per il corso di sicurezza").document_id
    record = Record(name, 1, {"nominativo": FieldValue(person, person, FieldStatus.EXTRACTED)},
                    source_document_id=document, record_key="p1-r1")
    ctx.repos.extractions.save_result(document, ExtractionResult("schema_x", "module_x", (record,)),
                                      tenant_id=ctx.tenant_id)
    ctx.repos.deadlines.upsert("dl-1", "module_x", "schema_x", "scadenza", f"{person} - corso", "2027-01-31", [30],
                               source_document_id=document, tenant_id=ctx.tenant_id)
    return document


@pytest.mark.offline
def test_candidates_report_places_and_never_the_text(admin, upload):
    document = _person_document(admin, upload)
    found = privacy.export_subject(admin, "text", "mario rossi", document_ids=[document]).candidates
    assert {(c.source, c.location) for c in found} >= {("document_pages", "page 1"),
                                                      ("extraction_records", "schema_x/p1-r1/nominativo"),
                                                      ("deadlines", "dl-1")}
    assert all(c.matches >= 1 and c.document_id == document for c in found)
    assert "Rossi" not in repr(found)


@pytest.mark.offline
def test_candidate_search_never_erases(admin, upload):
    document = _person_document(admin, upload)
    before = {t: _rows(f"SELECT * FROM {t}") for t in ("documents", "document_pages", "extraction_records", "deadlines")}
    privacy.export_subject(admin, "text", "Mario Rossi", document_ids=[document])
    assert {t: _rows(f"SELECT * FROM {t}") for t in before} == before and _rows("SELECT * FROM erasure_ledger") == []


@pytest.mark.offline
def test_candidate_search_stays_inside_the_given_documents_and_tenant(admin, other_tenant, upload):
    first = _person_document(admin, upload, "a.pdf")
    second = _person_document(admin, upload, "b.pdf")
    only = privacy.search_candidates(admin, "Mario Rossi", [first])
    assert {c.document_id for c in only} == {first} and second not in {c.document_id for c in only}
    with pytest.raises(NoDocuments):
        privacy.search_candidates(other_tenant, "Mario Rossi", [first])
    assert privacy.search_candidates(admin, "Mario Rossi", []) == ()          # an empty scope is nothing, not everything


@pytest.mark.offline
def test_candidate_search_reports_the_profile_fields(admin):
    admin.repos.profiles.save("Azienda", rsga_name="Mario Rossi", tenant_id=admin.tenant_id)
    found = privacy.search_candidates(admin, "mario rossi", [])
    assert [(c.source, c.location, c.document_id) for c in found] == [("company_profile", "rsga_name", None)]


# ----------------------------------------------------------------------------- erasure
@pytest.mark.offline
def test_erase_user_returns_a_receipt_with_an_alias_counts_and_what_stays(admin):
    seed_user(admin.repos, TENANT, "ana@example.org", events=2)
    receipt = privacy.erase_subject(admin, "user", "ana@example.org")
    assert receipt.alias == _alias("ana@example.org") and receipt.kind == "user"
    assert receipt.counts["retained_review_events"] == 2 and receipt.counts["conversations"] == 1
    assert receipt.retained == RETAINED and receipt.notice == RETENTION_NOTICE
    assert "ana@example.org" not in repr(receipt)


@pytest.mark.offline
def test_erase_without_a_key_is_refused_and_changes_nothing(admin, monkeypatch):
    seed_user(admin.repos, TENANT, "ana")
    before = _rows("SELECT * FROM documents")
    for value in (None, "short"):
        monkeypatch.delenv("ERASURE_KEY") if value is None else monkeypatch.setenv("ERASURE_KEY", value)
        with pytest.raises(ErasureNotConfigured) as caught:
            privacy.erase_subject(admin, "user", "ana")
        assert "short" not in str(caught.value)
    assert _rows("SELECT * FROM documents") == before and _rows("SELECT * FROM erasure_ledger") == []


@pytest.mark.offline
def test_erase_unknown_subject_is_not_found(admin):
    with pytest.raises(NotFound):
        privacy.erase_subject(admin, "user", "ghost")
    assert _rows("SELECT * FROM erasure_ledger") == []


@pytest.mark.offline
@pytest.mark.parametrize("kind", ["text", "company", ""])
def test_a_text_is_never_erased_by_match(admin, kind):
    with pytest.raises(ValueError):
        privacy.erase_subject(admin, kind, "Mario Rossi")


@pytest.mark.offline
def test_erase_needs_the_identity_of_the_requester(ctx):
    seed_user(ctx.repos, TENANT, "ana")
    with pytest.raises(ValueError, match="identity"):
        privacy.erase_subject(dataclasses.replace(ctx, reviewer_id=""), "user", "ana")


@pytest.mark.offline
def test_erase_is_blocked_by_a_running_job_and_changes_nothing(admin):
    seed_user(admin.repos, TENANT, "ana", jobs=0)
    admin.repos.jobs.create("kind", "ana", {}, tenant_id=admin.tenant_id)
    with pytest.raises(ErasureBlocked):
        privacy.erase_subject(admin, "user", "ana")
    assert _rows("SELECT * FROM erasure_ledger") == [] and _rows("SELECT * FROM conversations") != []


@pytest.mark.offline
def test_an_administrator_erasing_themselves_is_not_recorded_under_their_own_id(ctx):
    seed_user(ctx.repos, TENANT, "boss")
    privacy.erase_subject(dataclasses.replace(ctx, reviewer_id="boss"), "user", "boss")
    assert [r["requested_by"] for r in _rows("SELECT requested_by FROM erasure_ledger")] == [_alias("boss")]


@pytest.mark.offline
def test_erase_recipient_returns_a_fresh_alias_and_removes_the_address(admin):
    seed_recipient(admin.repos, TENANT, sent=1, pending=1)
    receipt = privacy.erase_subject(admin, "recipient", "mario@example.org", channel="email")
    assert receipt.alias.startswith("erased:") and receipt.counts["outbox_dropped"] == 1
    assert admin.repos.recipients.list_active(tenant_id=TENANT) == []
    assert "mario@example.org" not in " ".join(str(v) for t in ("alert_log", "alert_outbox", "erasure_ledger")
                                               for r in _rows(f"SELECT * FROM {t}") for v in r.values())


@pytest.mark.offline
def test_the_log_holds_the_alias_and_counts_but_never_the_subject(admin, caplog):
    seed_user(admin.repos, TENANT, "ana@example.org")
    with caplog.at_level(logging.DEBUG):
        receipt = privacy.erase_subject(admin, "user", "ana@example.org")
    assert receipt.alias in caplog.text and "ana@example.org" not in caplog.text


# ----------------------------------------------------------------------------- masking
def _two_reviewers(admin):
    ids = seed_user(admin.repos, TENANT, "ana@example.org", events=1)
    admin.repos.users.ensure("bea", tenant_id=TENANT)
    doc = ids["documents"][0]
    admin.repos.reviews.record_edits(doc, [ReviewEdit("schema_x", "altro", FieldValue("v", "v", FieldStatus.EDITED))],
                                     reviewer_id="bea", tenant_id=TENANT)
    return doc


@pytest.mark.offline
def test_the_audit_read_masks_an_erased_reviewer_but_not_the_others(admin):
    doc = _two_reviewers(admin)
    privacy.erase_subject(admin, "user", "ana@example.org")
    shown = {e.field_name: e.reviewer_id for e in review.list_audit_events(admin, doc)}
    assert shown == {"campo0": _alias("ana@example.org"), "altro": "bea"}


@pytest.mark.offline
def test_masking_never_alters_the_stored_events(admin):
    doc = _two_reviewers(admin)
    before = _rows("SELECT * FROM review_events ORDER BY rowid")
    privacy.erase_subject(admin, "user", "ana@example.org")
    review.list_audit_events(admin, doc)
    assert _rows("SELECT * FROM review_events ORDER BY rowid") == before
    assert "ana@example.org" in {r["reviewer_id"] for r in before}


@pytest.mark.offline
def test_without_any_erasure_the_audit_read_needs_no_key(admin, monkeypatch):
    doc = _two_reviewers(admin)
    monkeypatch.delenv("ERASURE_KEY")
    assert {e.reviewer_id for e in review.list_audit_events(admin, doc)} == {"ana@example.org", "bea"}


@pytest.mark.offline
def test_after_an_erasure_a_missing_key_refuses_the_read_instead_of_showing_the_id(admin, monkeypatch):
    doc = _two_reviewers(admin)
    privacy.erase_subject(admin, "user", "ana@example.org")
    monkeypatch.delenv("ERASURE_KEY")
    with pytest.raises(ErasureNotConfigured):
        review.list_audit_events(admin, doc)


@pytest.mark.offline
def test_a_person_who_comes_back_is_not_masked_retroactively(admin):
    doc = _two_reviewers(admin)
    privacy.erase_subject(admin, "user", "ana@example.org")
    admin.repos.users.ensure("ana@example.org", tenant_id=TENANT)
    admin.repos.reviews.record_edits(doc, [ReviewEdit("schema_x", "nuovo", FieldValue("v", "v", FieldStatus.EDITED))],
                                     reviewer_id="ana@example.org", tenant_id=TENANT)
    shown = {e.field_name: e.reviewer_id for e in review.list_audit_events(admin, doc)}
    assert shown["campo0"] == _alias("ana@example.org") and shown["nuovo"] == "ana@example.org"


@pytest.mark.offline
def test_masking_is_per_tenant(admin, other_tenant):
    _two_reviewers(admin)
    privacy.erase_subject(admin, "user", "ana@example.org")
    theirs = seed_user(other_tenant.repos, "tenant-b", "ana@example.org", events=1)      # the same subject string
    shown = {e.reviewer_id for e in review.list_audit_events(other_tenant, theirs["documents"][0])}
    assert shown == {"ana@example.org"}
    assert other_tenant.repos.privacy.erased_users(tenant_id="tenant-b") == {}


@pytest.mark.offline
def test_an_erased_user_cannot_resume_the_old_conversation(admin):
    from app.services import chat

    ids = seed_user(admin.repos, TENANT, "ana")
    asker = dataclasses.replace(admin, user_id="ana", reviewer_id="ana")
    chat.require_conversation(asker, ids["conversation"])
    privacy.erase_subject(admin, "user", "ana")
    with pytest.raises(NotFound):
        chat.require_conversation(asker, ids["conversation"])
