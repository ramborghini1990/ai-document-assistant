"""Audit trail and deadlines: the behaviour both backends must share."""
import pytest

from app.storage.errors import DeadlineIdConflict
from app.storage.protocols import ReviewEdit
from contract_support import edit, value


def _doc(backend, tenant="a"):
    return backend.repos.documents.add(backend.user(tenant), "doc.pdf", tenant_id=tenant).document_id


def _deadline(backend, deadline_id, due="2027-01-31", doc=None, tenant="a", description="d", limits=(30, 7)):
    backend.repos.deadlines.upsert(deadline_id, "m", "s", "f", description, due, list(limits), source_document="x.pdf",
                                   source_page=2, source_document_id=doc, tenant_id=tenant)


def _active(backend, tenant="a"):
    return [d.deadline_id for d in backend.repos.deadlines.list_active(tenant_id=tenant)]


# ----------------------------------------------------------------------------- audit trail
@pytest.mark.offline
@pytest.mark.parametrize("edits,reviewer", [
    ([edit()], ""), ([edit()], "   "), ([], "rev"),
    ([edit(), ReviewEdit(schema_name="s", field_name="f", old_value=value("1"), new_value=value("1"))], "rev"),
    ([edit(), "not an edit"], "rev")])
def test_a_malformed_review_writes_nothing(backend, edits, reviewer):
    doc = _doc(backend)
    with pytest.raises(ValueError):
        backend.repos.reviews.record_edits(doc, edits, reviewer_id=reviewer, tenant_id="a")
    assert backend.repos.reviews.list_events(doc, tenant_id="a") == []


@pytest.mark.offline
def test_events_keep_insertion_order_on_equal_timestamps_and_filter(backend):
    doc = _doc(backend)
    repo = backend.repos.reviews
    first = repo.record_edits(doc, [edit("1", "2", record_key="r1", reason="uno", source_page=3, module_id="m"),
                                    edit("1", "3", record_key="r2")], reviewer_id="rev", tenant_id="a")
    second = repo.record_edits(doc, [edit("2", "4", record_key="r1")], reviewer_id="rev2", tenant_id="a")
    assert repo.list_events(doc, tenant_id="a") == first + second
    assert repo.list_events(doc, record_key="r1", tenant_id="a") == [first[0], second[0]]
    assert repo.list_events(doc, schema_name="altro", tenant_id="a") == []
    assert first[0].reason == "uno" and first[0].source_page == 3 and first[0].reviewed_at.endswith("+00:00")


@pytest.mark.offline
def test_review_events_cannot_be_changed_or_deleted_at_database_level(backend):
    doc = _doc(backend)
    backend.repos.reviews.record_edits(doc, [edit()], reviewer_id="rev", tenant_id="a")
    before = backend.repos.reviews.list_events(doc, tenant_id="a")
    for attack in backend.append_only_attacks:
        with pytest.raises(backend.database_error, match="append-only"):
            backend.sql(attack)
    assert backend.repos.reviews.list_events(doc, tenant_id="a") == before


# ----------------------------------------------------------------------------- deadlines
@pytest.mark.offline
def test_upsert_updates_due_date_thresholds_and_reactivates(backend):
    _deadline(backend, "d1")
    assert backend.repos.deadlines.deactivate_all(tenant_id="a") == 1
    _deadline(backend, "d1", due="2027-03-01", description="nuova", limits=(5,))
    (row,) = backend.repos.deadlines.list_active(tenant_id="a")
    assert (row.due_date, row.description, row.thresholds, row.active) == ("2027-03-01", "nuova", (5,), True)
    assert (row.source_document, row.source_page, row.tenant_id) == ("x.pdf", 2, "a") and row.created_at


@pytest.mark.offline
def test_deadline_id_conflict_across_tenants_leaves_the_row_untouched(backend):
    _deadline(backend, "d1")
    before = backend.repos.deadlines.list_active(tenant_id="a")
    with pytest.raises(DeadlineIdConflict):
        _deadline(backend, "d1", due="2030-01-01", tenant="b")
    assert backend.repos.deadlines.list_active(tenant_id="a") == before and _active(backend, "b") == []


@pytest.mark.offline
def test_active_deadlines_are_soonest_first_with_ties_in_insertion_order(backend):
    for deadline_id, due in (("z", "2027-05-01"), ("b", "2027-01-01"), ("a", "2027-01-01")):
        _deadline(backend, deadline_id, due=due)
    assert _active(backend) == ["b", "a", "z"]


@pytest.mark.offline
def test_deactivation_is_scoped_by_upload_id_and_an_empty_scope_means_nothing(backend):
    _deadline(backend, "k", doc="up-1")
    _deadline(backend, "stale", doc="up-1")
    _deadline(backend, "other", doc="up-2")
    repo = backend.repos.deadlines
    assert repo.deactivate_missing([], [], tenant_id="a") == 0
    assert repo.deactivate_missing(["k"], ["up-1"], tenant_id="a") == 1
    assert sorted(_active(backend)) == ["k", "other"]
    assert repo.deactivate_missing([], ["up-1"], tenant_id="a") == 1               # empty keep list: all of up-1
    assert repo.deactivate_for_document("up-2", tenant_id="a") == 1 and _active(backend) == []


@pytest.mark.offline
@pytest.mark.parametrize("due", ["2027-02-30", "31/01/2027", ""])
def test_an_invalid_due_date_writes_nothing(backend, due):
    with pytest.raises(ValueError, match="due_date"):
        _deadline(backend, "d1", due=due)
    assert _active(backend) == []


@pytest.mark.offline
def test_only_the_active_deadlines_of_other_tenants_are_counted(backend):
    count = backend.repos.deadlines.count_active_other_tenants
    assert count(tenant_id="a") == 0
    _deadline(backend, "mine")
    _deadline(backend, "theirs-1", tenant="b", doc="up-b")
    _deadline(backend, "theirs-2", tenant="c")
    assert count(tenant_id="a") == 2 and count(tenant_id="b") == 2
    backend.repos.deadlines.deactivate_for_document("up-b", tenant_id="b")
    assert count(tenant_id="a") == 1
