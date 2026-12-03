"""Input validators (`prepare`) and row mappers (`rows`) shared by the SQLite and PostgreSQL repositories, so
the two backends cannot drift. The repository behaviour itself is covered by `test_storage_*.py` and the contract
suite."""
import pytest

from app.domain.jobs import JobStatus
from app.domain.models import FieldStatus, FieldValue
from app.storage import prepare, rows
from app.storage.protocols import ReviewEdit


def _value(raw: str) -> FieldValue:
    return FieldValue(raw_value=raw, normalized_value=raw, status=FieldStatus.EXTRACTED)


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["2027-1-1", "20270101", "2027-02-30", "", None, 20270101])
def test_iso_date_never_guesses_a_shape(bad):
    with pytest.raises(ValueError):
        prepare.iso_date("upsert", bad)


@pytest.mark.offline
def test_iso_date_returns_the_value_unchanged():
    assert prepare.iso_date("upsert", "2028-02-29") == "2028-02-29"


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["30", b"30", [-1], [True], [1.5], None])
def test_thresholds_reject_anything_but_non_negative_ints(bad):
    with pytest.raises(ValueError):
        prepare.thresholds("upsert", bad)


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["d1", b"d1", [""], [None], 5])
def test_scope_ids_reject_a_bare_string_and_blank_items(bad):
    with pytest.raises(ValueError):
        prepare.scope_ids("deactivate_missing", "document_ids", bad)


@pytest.mark.offline
@pytest.mark.parametrize("pages", [[], "text", [{"page_number": 1}], [{"page_number": True, "text": "a"}],
                                   [{"page_number": 1, "text": "a"}, {"page_number": 1, "text": "b"}],
                                   [{"page_number": 1, "text": "a", "extra": object()}]])
def test_pages_are_validated_as_a_whole(pages):
    with pytest.raises(ValueError):
        prepare.pages(pages)


@pytest.mark.offline
def test_pages_keep_order_and_extra_keys():
    got = prepare.pages([{"page_number": 2, "text": "b", "is_scanned": True}, {"page_number": 1, "text": "a"}])
    assert got == [(0, 2, "b", '{"is_scanned": true}'), (1, 1, "a", "{}")]
    assert rows.to_page(2, "b", '{"is_scanned": true}') == {"page_number": 2, "text": "b", "is_scanned": True}


@pytest.mark.offline
def test_review_edit_without_a_change_is_rejected():
    edit = ReviewEdit(schema_name="s", field_name="f", new_value=_value("1"), old_value=_value("1"))
    with pytest.raises(ValueError, match="unchanged"):
        prepare.review_edit(0, edit)


@pytest.mark.offline
@pytest.mark.parametrize("value", [None, "x", ["a"], {"k": float("nan")}, {"k": b"bytes"}])
def test_json_object_rejects_non_objects_and_non_json(value):
    with pytest.raises(ValueError):
        prepare.json_object("params", value)


@pytest.mark.offline
@pytest.mark.parametrize("value", [-1, True, 1.5, "1"])
def test_count_rejects_non_counts(value):
    with pytest.raises(ValueError):
        prepare.count(value, "done")


def _job_row(**overrides):
    row = {"id": "j1", "tenant_id": "t", "kind": "k", "status": "queued", "requested_by": "r", "params_json": "{}",
           "progress_done": 0, "progress_total": 0, "result_json": None, "error_code": None, "error_message": None,
           "created_at": "2026-12-03T10:00:00.000000+00:00", "started_at": None, "heartbeat_at": None,
           "finished_at": None}
    row.update(overrides)
    return row


@pytest.mark.offline
def test_a_plain_mapping_maps_to_a_job():
    job = rows.to_job(_job_row())
    assert job.job_id == "j1" and job.status is JobStatus.QUEUED and dict(job.params) == {}


@pytest.mark.offline
@pytest.mark.parametrize("column,value", [("status", "paused"), ("params_json", "[1]"), ("params_json", None),
                                          ("result_json", "{broken")])
def test_a_corrupt_job_row_raises_naming_the_job(column, value):
    with pytest.raises(ValueError, match=r"jobs\[j1\]"):
        rows.to_job(_job_row(**{column: value}))
