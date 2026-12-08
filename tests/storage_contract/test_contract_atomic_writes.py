"""Compare-and-set writes (ADR 0011): the behaviour both backends must share. A write names what its caller read; when
that is no longer what is stored, nothing is written."""
from dataclasses import replace

import pytest

from app.storage.errors import DeadlineIdConflict, NotFound, ResultConflict
from app.storage.protocols import DeadlineWrite, ResultWrite
from contract_support import edit, result


def _doc(backend, tenant="a"):
    return backend.repos.documents.add(backend.user(tenant), "doc.pdf", tenant_id=tenant).document_id


def _stored(backend, document_id, tenant="a"):
    return backend.repos.extractions.load_result(document_id, "schema_x", tenant_id=tenant)


def _events(backend, document_id, tenant="a"):
    return backend.repos.reviews.list_events(document_id, tenant_id=tenant)


def _replace(backend, *writes, reviewer="rev", tenant="a"):
    return backend.repos.extractions.replace_results(list(writes), reviewer_id=reviewer, tenant_id=tenant)


# ----------------------------------------------------------------------------- replace_results
@pytest.mark.offline
def test_replace_results_saves_the_result_and_its_audit_events(backend):
    doc = _doc(backend)
    backend.repos.extractions.save_result(doc, result(doc), tenant_id="a")
    events = _replace(backend, ResultWrite(doc, result(doc, "p1-r2"), _stored(backend, doc), (edit(), edit("1", "3"))))
    assert _stored(backend, doc) == result(doc, "p1-r2")
    assert events == _events(backend, doc) and [e.reviewer_id for e in events] == ["rev", "rev"]


@pytest.mark.offline
def test_replace_results_creates_a_result_that_was_expected_to_be_absent(backend):
    doc = _doc(backend)
    assert _replace(backend, ResultWrite(doc, result(doc), None), reviewer="") == []      # no edit, no reviewer needed
    assert _stored(backend, doc) == result(doc)


@pytest.mark.offline
@pytest.mark.parametrize("stored,expected", [
    (("p1-r1",), None),                    # someone stored a result the caller did not see
    (("p1-r1",), ("p1-r2",)),              # someone changed it
    (None, ("p1-r1",)),                    # someone removed it
])
def test_replace_results_refuses_a_changed_or_unexpectedly_present_result(backend, stored, expected):
    doc = _doc(backend)
    if stored:
        backend.repos.extractions.save_result(doc, result(doc, *stored), tenant_id="a")
    before = _stored(backend, doc)
    with pytest.raises(ResultConflict):
        _replace(backend, ResultWrite(doc, result(doc, "nuovo"), None if expected is None else result(doc, *expected),
                                      (edit(),)))
    assert _stored(backend, doc) == before and _events(backend, doc) == []


@pytest.mark.offline
def test_replace_results_is_all_or_nothing(backend):
    first, second = _doc(backend), _doc(backend)
    for doc in (first, second):
        backend.repos.extractions.save_result(doc, result(doc), tenant_id="a")
    good = ResultWrite(first, result(first, "nuovo"), result(first), (edit(),))
    with pytest.raises(ResultConflict):
        _replace(backend, good, ResultWrite(second, result(second, "nuovo"), None, (edit(),)))
    backend.repos.documents.mark_removed(second, tenant_id="a")
    with pytest.raises(NotFound):
        _replace(backend, good, ResultWrite(second, result(second, "nuovo"), None))
    assert _stored(backend, first) == result(first) and _events(backend, first) == []


@pytest.mark.offline
def test_replace_results_validates_everything_before_writing(backend):
    doc, other = _doc(backend), _doc(backend)
    fine = ResultWrite(doc, result(doc), None)
    for writes, reviewer in (
            ([], "rev"),
            ([fine, fine], "rev"),                                          # the same (document, schema) twice
            ([ResultWrite(doc, result(doc), None, (edit(),))], "  "),       # an audit event needs a reviewer
            ([fine, ResultWrite(other, result(doc), None)], "rev"),         # records of another upload
            ([fine, "not a write"], "rev"),
            ([ResultWrite(doc, result(doc), None, (replace(edit(), schema_name="altro"),))], "rev"),
            ([ResultWrite(doc, result(doc), None, (edit(module_id="altro"),))], "rev")):   # filed under another result
        with pytest.raises(ValueError):
            backend.repos.extractions.replace_results(writes, reviewer_id=reviewer, tenant_id="a")
    assert _stored(backend, doc) is None and _events(backend, doc) == []


# ----------------------------------------------------------------------------- deadlines
def _deadline(document_id, deadline_id, due="2027-01-31"):
    return DeadlineWrite(deadline_id=deadline_id, module_id="m", schema_name="s", field_name="f", description="d",
                         due_date=due, thresholds=(30, 7), source_document_id=document_id, source_document="doc.pdf",
                         source_page=1)


def _extracted(backend, tenant="a"):
    doc = _doc(backend, tenant)
    backend.repos.extractions.save_result(doc, result(doc), tenant_id=tenant)
    return doc


def _sync(backend, writes, expected, tenant="a"):
    return backend.repos.deadlines.sync_documents(writes, expected=expected, tenant_id=tenant)


def _active(backend, tenant="a"):
    return {d.deadline_id: d.due_date for d in backend.repos.deadlines.list_active(tenant_id=tenant)}


@pytest.mark.offline
def test_sync_documents_upserts_and_deactivates_only_inside_its_documents(backend):
    first, second = _extracted(backend), _extracted(backend)
    seen = {first: {"schema_x": result(first)}}
    _sync(backend, [_deadline(first, "vecchia")], seen)
    _sync(backend, [_deadline(second, "altrui")], {second: {"schema_x": result(second)}})
    assert _sync(backend, [_deadline(first, "nuova", "2027-03-31")], seen) == 1        # "vecchia" is stale
    assert _active(backend) == {"nuova": "2027-03-31", "altrui": "2027-01-31"}


@pytest.mark.offline
def test_sync_documents_refuses_results_that_changed_since_they_were_read(backend):
    doc = _extracted(backend)
    for stale in ({}, {"schema_x": result(doc, "altro")}, {"schema_x": result(doc), "in_piu": result(doc)}):
        with pytest.raises(ResultConflict):
            _sync(backend, [_deadline(doc, "x")], {doc: stale})
    assert _active(backend) == {}


@pytest.mark.offline
def test_sync_documents_is_all_or_nothing_and_tenant_scoped(backend):
    doc, theirs = _extracted(backend), _extracted(backend, "b")
    _sync(backend, [_deadline(theirs, "loro")], {theirs: {"schema_x": result(theirs)}}, tenant="b")
    _sync(backend, [_deadline(doc, "tenere")], {doc: {"schema_x": result(doc)}})
    seen = {doc: {"schema_x": result(doc)}}
    with pytest.raises(DeadlineIdConflict):                        # the second id belongs to the other tenant
        _sync(backend, [_deadline(doc, "nuova"), _deadline(doc, "loro", "2099-01-01")], seen)
    with pytest.raises(NotFound):
        _sync(backend, [_deadline(theirs, "z")], {theirs: {"schema_x": result(theirs)}})
    backend.repos.documents.mark_removed(doc, tenant_id="a")
    with pytest.raises(NotFound):
        _sync(backend, [_deadline(doc, "tenere")], seen)           # never reactivated for a removed document
    assert _active(backend) == {} and _active(backend, "b") == {"loro": "2027-01-31"}


@pytest.mark.offline
def test_sync_documents_validates_its_scope_before_writing(backend):
    doc = _extracted(backend)
    seen = {doc: {"schema_x": result(doc)}}
    for writes, expected in (([_deadline("altro", "x")], seen), ([_deadline(doc, "x")], {}),
                             (["not a deadline"], seen), ([_deadline(doc, "x", "31/01/2027")], seen)):
        with pytest.raises(ValueError):
            _sync(backend, writes, expected)
    assert _sync(backend, [], {}) == 0 and _active(backend) == {}


@pytest.mark.offline
def test_mark_removed_deactivates_its_deadlines(backend):
    doc, other = _extracted(backend), _extracted(backend)
    for target in (doc, other):
        _sync(backend, [_deadline(target, f"dl-{target}")], {target: {"schema_x": result(target)}})
    backend.repos.documents.mark_removed(doc, tenant_id="a")
    assert list(_active(backend)) == [f"dl-{other}"]
