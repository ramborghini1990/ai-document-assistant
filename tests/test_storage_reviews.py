"""ReviewRepository (SQLite): append-only audit trail of human edits, with reviewer and UTC timestamp (ISO 14001)."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.database.database import create_user
from app.domain.models import FieldStatus, FieldValue
from app.storage.connection import connection
from app.storage.errors import NotFound
from app.storage.protocols import ReviewEdit
from app.storage.sqlite_documents import SqliteDocumentRepository
from app.storage.sqlite_reviews import SqliteReviewRepository

OLD = FieldValue("40,00", 40.0, FieldStatus.EXTRACTED)
NEW = FieldValue("45", 45.0, FieldStatus.EDITED)
FIXED = datetime(2026, 12, 2, 10, 30, tzinfo=timezone(timedelta(hours=1)))


def _edit(**over):
    base = dict(schema_name="sch_a", field_name="litri", new_value=NEW, old_value=OLD,
                module_id="mod_a", record_key="p1-r1", source_page=1)
    base.update(over)
    return ReviewEdit(**base)


@pytest.fixture
def docs():
    return SqliteDocumentRepository()


@pytest.fixture
def repo():
    return SqliteReviewRepository(clock=lambda: FIXED)


@pytest.fixture
def doc_id(docs):
    return docs.add(create_user(), "a.pdf", tenant_id="t1").document_id


def _count(sql="SELECT COUNT(*) FROM review_events", params=()):
    with connection() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ----------------------------------------------------------------------------- who and when
@pytest.mark.offline
def test_record_edits_persists_reviewer_and_utc_timestamp(repo, doc_id):
    (event,) = repo.record_edits(doc_id, [_edit()], reviewer_id="auditor-7", tenant_id="t1")
    assert event.reviewer_id == "auditor-7"
    assert event.reviewed_at == "2026-12-02T09:30:00.000000+00:00"          # converted to UTC, offset kept
    (stored,) = repo.list_events(doc_id, tenant_id="t1")
    assert stored == event
    assert (stored.tenant_id, stored.document_id, stored.schema_name, stored.module_id) == ("t1", doc_id, "sch_a", "mod_a")
    assert (stored.record_key, stored.source_page, stored.field_name) == ("p1-r1", 1, "litri")
    assert stored.old_value == OLD and stored.new_value == NEW


@pytest.mark.offline
@pytest.mark.parametrize("bad", [None, "", "   ", 7])
def test_blank_or_missing_reviewer_rejected_and_never_defaulted(repo, doc_id, bad):
    with pytest.raises(ValueError, match="reviewer_id"):
        repo.record_edits(doc_id, [_edit()], reviewer_id=bad, tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
def test_a_naive_clock_is_rejected_the_timezone_is_never_guessed(doc_id):
    naive = SqliteReviewRepository(clock=lambda: datetime(2026, 12, 2, 10, 30))
    with pytest.raises(ValueError, match="timezone"):
        naive.record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
def test_the_default_clock_stamps_a_current_utc_time(doc_id):
    (event,) = SqliteReviewRepository().record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t1")
    stamped = datetime.fromisoformat(event.reviewed_at)
    assert stamped.utcoffset() == timedelta(0)
    assert abs(datetime.now(timezone.utc) - stamped) < timedelta(minutes=1)


@pytest.mark.offline
def test_a_batch_is_one_transaction_with_one_reviewer_and_timestamp(repo, doc_id):
    events = repo.record_edits(
        doc_id, [_edit(field_name="litri"), _edit(field_name="km", old_value=None)], reviewer_id="u1", tenant_id="t1")
    assert [e.field_name for e in events] == ["litri", "km"]
    assert len({(e.reviewer_id, e.reviewed_at) for e in events}) == 1
    assert events[1].old_value is None            # a field added by hand has no previous value


@pytest.mark.offline
def test_a_bad_edit_in_a_batch_writes_nothing(repo, doc_id):
    with pytest.raises(ValueError, match=r"edits\[1\]"):
        repo.record_edits(doc_id, [_edit(), _edit(field_name="  ")], reviewer_id="u1", tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
def test_a_failure_while_writing_rolls_the_whole_batch_back(repo, doc_id):
    with connection() as conn:
        conn.executescript("CREATE TRIGGER fail_ev BEFORE INSERT ON review_events WHEN NEW.field_name = 'km' "
                           "BEGIN SELECT RAISE(ABORT, 'disk full'); END;")
    with pytest.raises(sqlite3.DatabaseError, match="disk full"):
        repo.record_edits(doc_id, [_edit(field_name="litri"), _edit(field_name="km")], reviewer_id="u1", tenant_id="t1")
    with connection() as conn:
        conn.execute("DROP TRIGGER fail_ev")
    assert _count() == 0


# ----------------------------------------------------------------------------- append-only
@pytest.mark.offline
def test_events_are_append_only_update_raises(repo, doc_id):
    repo.record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        with connection() as conn:
            conn.execute("UPDATE review_events SET reviewer_id = 'someone-else'")
    assert repo.list_events(doc_id, tenant_id="t1")[0].reviewer_id == "u1"


@pytest.mark.offline
def test_events_are_append_only_delete_raises(repo, doc_id):
    repo.record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t1")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        with connection() as conn:
            conn.execute("DELETE FROM review_events")
    assert _count() == 1


@pytest.mark.offline
def test_the_protocol_has_no_way_to_update_or_delete_an_event():
    from app.storage.protocols import ReviewRepository
    public = {n for n in vars(ReviewRepository) if not n.startswith("_")}
    assert public == {"record_edits", "list_events"}


# ----------------------------------------------------------------------------- values and statuses
@pytest.mark.offline
@pytest.mark.parametrize("old_status, new_status", [
    (FieldStatus.EXTRACTED, FieldStatus.EDITED),
    (FieldStatus.UNCERTAIN, FieldStatus.EDITED),
    (FieldStatus.MISSING, FieldStatus.EDITED),
    (FieldStatus.CALCULATED, FieldStatus.EDITED),
])
def test_old_and_new_field_values_roundtrip_exactly(repo, doc_id, old_status, new_status):
    old = FieldValue(None if old_status is FieldStatus.MISSING else "1", None if old_status in (
        FieldStatus.MISSING, FieldStatus.UNCERTAIN) else 1.0, old_status)
    new = FieldValue("2", 2.0, new_status)
    repo.record_edits(doc_id, [_edit(old_value=old, new_value=new)], reviewer_id="u1", tenant_id="t1")
    (stored,) = repo.list_events(doc_id, tenant_id="t1")
    assert stored.old_value == old and stored.new_value == new
    assert stored.old_value.status is old_status and stored.new_value.status is new_status


@pytest.mark.offline
def test_a_status_outside_the_contract_cannot_be_constructed_or_passed():
    with pytest.raises(ValueError):
        FieldValue("1", 1.0, "MAYBE")                       # the domain model refuses it first


@pytest.mark.offline
def test_a_plain_dict_is_not_accepted_as_a_value(repo, doc_id):
    as_dict = {"raw_value": "2", "normalized_value": 2.0, "status": "FOO"}
    with pytest.raises(ValueError, match="new_value"):
        repo.record_edits(doc_id, [_edit(new_value=as_dict)], reviewer_id="u1", tenant_id="t1")
    with pytest.raises(ValueError, match="old_value"):
        repo.record_edits(doc_id, [_edit(old_value=as_dict)], reviewer_id="u1", tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
def test_an_edit_that_changes_nothing_is_rejected(repo, doc_id):
    with pytest.raises(ValueError, match="unchanged"):
        repo.record_edits(doc_id, [_edit(old_value=NEW, new_value=NEW)], reviewer_id="u1", tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
def test_non_finite_values_are_rejected(repo, doc_id):
    nan = FieldValue("x", float("nan"), FieldStatus.CALCULATED)
    with pytest.raises(ValueError, match="new_value"):
        repo.record_edits(doc_id, [_edit(new_value=nan)], reviewer_id="u1", tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
@pytest.mark.parametrize("over, match", [
    (dict(schema_name=""), "schema_name"),
    (dict(field_name=None), "field_name"),
    (dict(record_key="  "), "record_key"),
    (dict(source_page="1"), "source_page"),
    (dict(source_page=True), "source_page"),
    (dict(reason=" "), "reason"),
    (dict(module_id=""), "module_id"),
])
def test_malformed_edit_fields_are_rejected(repo, doc_id, over, match):
    with pytest.raises(ValueError, match=match):
        repo.record_edits(doc_id, [_edit(**over)], reviewer_id="u1", tenant_id="t1")
    assert _count() == 0


@pytest.mark.offline
@pytest.mark.parametrize("edits", [[], "x", None, [object()]])
def test_edits_must_be_a_non_empty_list_of_review_edits(repo, doc_id, edits):
    with pytest.raises(ValueError, match="edits"):
        repo.record_edits(doc_id, edits, reviewer_id="u1", tenant_id="t1")


@pytest.mark.offline
def test_optional_context_and_reason_are_stored(repo, doc_id):
    repo.record_edits(doc_id, [_edit(record_key=None, source_page=None, module_id=None, reason="refuso nel PDF")],
                      reviewer_id="u1", tenant_id="t1")
    (stored,) = repo.list_events(doc_id, tenant_id="t1")
    assert (stored.record_key, stored.source_page, stored.module_id, stored.reason) == (None, None, None, "refuso nel PDF")


# ----------------------------------------------------------------------------- tenancy and lifecycle
@pytest.mark.offline
def test_unknown_or_other_tenant_document_notfound(repo, doc_id):
    with pytest.raises(NotFound):
        repo.record_edits("missing", [_edit()], reviewer_id="u1", tenant_id="t1")
    with pytest.raises(NotFound):
        repo.record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t2")
    assert _count() == 0


@pytest.mark.offline
def test_list_is_tenant_scoped_filtered_and_ordered(repo, docs, doc_id):
    other = docs.add(create_user(), "b.pdf", tenant_id="t2").document_id
    repo.record_edits(doc_id, [_edit(field_name="a", record_key="p1-r1")], reviewer_id="u1", tenant_id="t1")
    repo.record_edits(doc_id, [_edit(field_name="b", record_key="p1-r2", schema_name="sch_b")],
                      reviewer_id="u2", tenant_id="t1")
    repo.record_edits(other, [_edit(field_name="c")], reviewer_id="u3", tenant_id="t2")
    assert [e.field_name for e in repo.list_events(doc_id, tenant_id="t1")] == ["a", "b"]
    assert [e.field_name for e in repo.list_events(doc_id, tenant_id="t1", schema_name="sch_b")] == ["b"]
    assert [e.field_name for e in repo.list_events(doc_id, tenant_id="t1", record_key="p1-r1")] == ["a"]
    assert repo.list_events(doc_id, tenant_id="t2") == []
    assert [e.reviewer_id for e in repo.list_events(other, tenant_id="t2")] == ["u3"]


@pytest.mark.offline
def test_events_survive_document_removal_but_new_ones_are_refused(repo, docs, doc_id):
    repo.record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t1")
    docs.mark_removed(doc_id, tenant_id="t1")
    assert len(repo.list_events(doc_id, tenant_id="t1")) == 1
    with pytest.raises(NotFound):
        repo.record_edits(doc_id, [_edit(field_name="km")], reviewer_id="u1", tenant_id="t1")
    assert _count() == 1


@pytest.mark.offline
def test_tenant_defaults_and_blank_tenant_rejected(repo, docs, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    doc = docs.add(create_user(), "a.pdf").document_id
    (event,) = repo.record_edits(doc, [_edit()], reviewer_id="u1")
    assert event.tenant_id == "acme"
    with pytest.raises(ValueError, match="tenant_id"):
        repo.list_events(doc, tenant_id=" ")


@pytest.mark.offline
def test_a_corrupt_stored_value_raises_on_read(repo, doc_id):
    repo.record_edits(doc_id, [_edit()], reviewer_id="u1", tenant_id="t1")
    with connection() as conn:
        conn.execute("DROP TRIGGER review_events_no_update")           # simulate tampering outside the repository
        conn.execute("UPDATE review_events SET new_json = replace(new_json, 'EDITED', 'MAYBE')")
    with pytest.raises(ValueError, match="status"):
        repo.list_events(doc_id, tenant_id="t1")
