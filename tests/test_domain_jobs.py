"""Job vocabulary (ADR 0003): small closed sets, kept apart from the field-status contract."""
import pytest

from app.domain.jobs import TERMINAL_STATUSES, JobKind, JobStatus
from app.domain.models import FieldStatus


@pytest.mark.offline
def test_job_statuses_are_exactly_the_four_lifecycle_states():
    assert {s.value for s in JobStatus} == {"queued", "running", "succeeded", "failed"}


@pytest.mark.offline
def test_terminal_statuses_are_succeeded_and_failed_only():
    assert TERMINAL_STATUSES == frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED})


@pytest.mark.offline
def test_job_kinds_are_exactly_ingestion_and_the_two_extractions():
    assert {k.value for k in JobKind} == {"ingest_document", "extract_manual", "extract_pipeline"}


@pytest.mark.offline
def test_no_alert_dispatch_kind_exists():
    assert not any("dispatch" in k.value or "alert" in k.value for k in JobKind)


@pytest.mark.offline
def test_field_status_contract_is_untouched_by_job_statuses():
    assert {s.value for s in FieldStatus} == {"EXTRACTED", "EDITED", "CALCULATED", "UNCERTAIN", "MISSING"}
    assert {s.value for s in JobStatus}.isdisjoint({s.value for s in FieldStatus})


@pytest.mark.offline
def test_unknown_values_are_rejected_not_guessed():
    with pytest.raises(ValueError):
        JobStatus("done")
    with pytest.raises(ValueError):
        JobKind("dispatch_alerts")
