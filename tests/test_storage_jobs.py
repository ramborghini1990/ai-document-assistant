"""JobRepository (SQLite): tenant isolation, compare-and-set transitions, persistence and strict reads (ADR 0003)."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.domain.jobs import JobStatus
from app.storage.connection import connection
from app.storage.sqlite_jobs import SqliteJobRepository

T0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
PARAMS = {"name": "fattura.pdf", "document_ids": ["d1", "d2"]}


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def repo(clock: Clock) -> SqliteJobRepository:
    return SqliteJobRepository(clock)


def _make(repo, tenant="t1", kind="ingest_document", who="rev-1", params=None):
    return repo.create(kind, who, params if params is not None else PARAMS, tenant_id=tenant)


def _count(sql, params=()):
    with connection() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ----------------------------------------------------------------------------- create / get
@pytest.mark.offline
def test_create_get_roundtrip_starts_queued(repo):
    job = _make(repo)
    assert job.status is JobStatus.QUEUED
    assert (job.kind, job.requested_by, job.tenant_id) == ("ingest_document", "rev-1", "t1")
    assert dict(job.params) == PARAMS
    assert job.created_at == "2026-12-02T10:00:00.000000+00:00"
    assert (job.started_at, job.finished_at, job.heartbeat_at, job.result) == (None, None, None, None)
    assert (job.error_code, job.error_message, job.progress_done, job.progress_total) == (None, None, 0, 0)
    assert repo.get(job.job_id, tenant_id="t1") == job


@pytest.mark.offline
def test_job_ids_are_uuids_and_unique(repo):
    import uuid
    a, b = _make(repo), _make(repo)
    assert a.job_id != b.job_id
    assert str(uuid.UUID(a.job_id)) == a.job_id


@pytest.mark.offline
def test_get_unknown_id_is_none(repo):
    assert repo.get("nope", tenant_id="t1") is None


@pytest.mark.offline
def test_another_tenant_cannot_see_a_job(repo):
    job = _make(repo, tenant="t1")
    assert repo.get(job.job_id, tenant_id="t2") is None
    assert repo.list_jobs(tenant_id="t2") == []


@pytest.mark.offline
def test_another_tenant_cannot_change_a_job(repo):
    job = _make(repo, tenant="t1")
    assert repo.claim_running(job.job_id, tenant_id="t2") is False
    assert repo.mark_failed(job.job_id, "x", "y", tenant_id="t2") is False
    assert repo.fail_if_stale(job.job_id, status=JobStatus.QUEUED, older_than_seconds=0, error_code="x",
                              error_message="y", tenant_id="t2") is False
    assert repo.get(job.job_id, tenant_id="t1").status is JobStatus.QUEUED


@pytest.mark.offline
def test_default_tenant_flows_through(repo, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    job = repo.create("ingest_document", "rev-1", {})
    assert job.tenant_id == "acme"
    assert repo.get(job.job_id).job_id == job.job_id
    assert repo.get(job.job_id, tenant_id="acme") is not None
    assert repo.get(job.job_id, tenant_id="other") is None


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "   "])
def test_blank_tenant_raises_and_never_falls_back(repo, bad):
    with pytest.raises(ValueError):
        repo.create("ingest_document", "rev-1", {}, tenant_id=bad)
    with pytest.raises(ValueError):
        repo.get("x", tenant_id=bad)
    with pytest.raises(ValueError):
        repo.list_jobs(tenant_id=bad)


# ----------------------------------------------------------------------------- validation before any write
@pytest.mark.offline
@pytest.mark.parametrize("kind,who,params", [
    ("", "rev", {}), ("  ", "rev", {}), ("k", "", {}), ("k", "  ", {}),
    ("k", "rev", {"blob": b"bytes"}), ("k", "rev", {"x": float("nan")}), ("k", "rev", ["not", "a", "mapping"]),
])
def test_invalid_input_is_rejected_and_writes_nothing(repo, kind, who, params):
    with pytest.raises(ValueError):
        repo.create(kind, who, params, tenant_id="t1")
    assert _count("SELECT COUNT(*) FROM jobs") == 0


@pytest.mark.offline
def test_naive_clock_is_rejected_and_writes_nothing():
    naive = SqliteJobRepository(lambda: datetime(2026, 12, 2, 10, 0))
    with pytest.raises(ValueError, match="timezone"):
        naive.create("k", "rev", {}, tenant_id="t1")
    assert _count("SELECT COUNT(*) FROM jobs") == 0


# ----------------------------------------------------------------------------- transitions
@pytest.mark.offline
def test_claim_running_is_compare_and_set(repo, clock):
    job = _make(repo)
    clock.advance(5)
    assert repo.claim_running(job.job_id, tenant_id="t1") is True
    assert repo.claim_running(job.job_id, tenant_id="t1") is False          # a duplicate delivery loses
    got = repo.get(job.job_id, tenant_id="t1")
    assert got.status is JobStatus.RUNNING
    assert got.started_at == got.heartbeat_at == "2026-12-02T10:00:05.000000+00:00"


@pytest.mark.offline
def test_claim_unknown_job_is_false(repo):
    assert repo.claim_running("nope", tenant_id="t1") is False


@pytest.mark.offline
def test_success_stores_the_result_and_is_terminal(repo, clock):
    job = _make(repo)
    repo.claim_running(job.job_id, tenant_id="t1")
    clock.advance(3)
    assert repo.mark_succeeded(job.job_id, {"document_id": "d1", "chunks": 4}, tenant_id="t1") is True
    got = repo.get(job.job_id, tenant_id="t1")
    assert got.status is JobStatus.SUCCEEDED and dict(got.result) == {"document_id": "d1", "chunks": 4}
    assert got.finished_at == "2026-12-02T10:00:03.000000+00:00"
    assert repo.mark_succeeded(job.job_id, {"other": 1}, tenant_id="t1") is False
    assert repo.mark_failed(job.job_id, "x", "y", tenant_id="t1") is False
    assert repo.claim_running(job.job_id, tenant_id="t1") is False
    assert repo.get(job.job_id, tenant_id="t1") == got


@pytest.mark.offline
def test_success_requires_a_running_job(repo):
    job = _make(repo)
    assert repo.mark_succeeded(job.job_id, {}, tenant_id="t1") is False
    assert repo.get(job.job_id, tenant_id="t1").status is JobStatus.QUEUED


@pytest.mark.offline
def test_failure_from_queued_or_running_keeps_code_and_message(repo):
    queued, running = _make(repo), _make(repo)
    repo.claim_running(running.job_id, tenant_id="t1")
    assert repo.mark_failed(queued.job_id, "queue_unavailable", "broker down", tenant_id="t1") is True
    assert repo.mark_failed(running.job_id, "unreadable_document", "vuoto", tenant_id="t1") is True
    a, b = repo.get(queued.job_id, tenant_id="t1"), repo.get(running.job_id, tenant_id="t1")
    assert (a.status, a.error_code, a.error_message) == (JobStatus.FAILED, "queue_unavailable", "broker down")
    assert (b.status, b.error_code, b.error_message) == (JobStatus.FAILED, "unreadable_document", "vuoto")
    assert a.finished_at and b.finished_at and a.result is None


@pytest.mark.offline
@pytest.mark.parametrize("code,message", [("", "m"), (" ", "m"), ("c", ""), ("c", " ")])
def test_failure_needs_a_code_and_a_message(repo, code, message):
    job = _make(repo)
    with pytest.raises(ValueError):
        repo.mark_failed(job.job_id, code, message, tenant_id="t1")
    assert repo.get(job.job_id, tenant_id="t1").status is JobStatus.QUEUED


@pytest.mark.offline
def test_non_json_result_is_rejected_and_the_job_stays_running(repo):
    job = _make(repo)
    repo.claim_running(job.job_id, tenant_id="t1")
    with pytest.raises(ValueError):
        repo.mark_succeeded(job.job_id, {"x": object()}, tenant_id="t1")
    assert repo.get(job.job_id, tenant_id="t1").status is JobStatus.RUNNING


# ----------------------------------------------------------------------------- progress
@pytest.mark.offline
def test_progress_only_while_running_and_never_decreases(repo, clock):
    job = _make(repo)
    assert repo.update_progress(job.job_id, 1, 4, tenant_id="t1") is False      # queued: ignored
    repo.claim_running(job.job_id, tenant_id="t1")
    clock.advance(1)
    assert repo.update_progress(job.job_id, 2, 4, tenant_id="t1") is True
    assert repo.update_progress(job.job_id, 1, 4, tenant_id="t1") is False      # going back is ignored
    got = repo.get(job.job_id, tenant_id="t1")
    assert (got.progress_done, got.progress_total) == (2, 4)
    assert got.heartbeat_at == "2026-12-02T10:00:01.000000+00:00"
    repo.mark_succeeded(job.job_id, {}, tenant_id="t1")
    assert repo.update_progress(job.job_id, 4, 4, tenant_id="t1") is False      # terminal: ignored


@pytest.mark.offline
@pytest.mark.parametrize("done,total", [(-1, 3), (1, -3), (5, 3), (True, 3), (1.5, 3)])
def test_invalid_progress_is_rejected(repo, done, total):
    job = _make(repo)
    repo.claim_running(job.job_id, tenant_id="t1")
    with pytest.raises(ValueError):
        repo.update_progress(job.job_id, done, total, tenant_id="t1")
    assert repo.get(job.job_id, tenant_id="t1").progress_done == 0


# ----------------------------------------------------------------------------- staleness
@pytest.mark.offline
def test_running_job_goes_stale_after_the_heartbeat_window(repo, clock):
    job = _make(repo)
    repo.claim_running(job.job_id, tenant_id="t1")
    clock.advance(100)
    fresh = repo.fail_if_stale(job.job_id, status=JobStatus.RUNNING, older_than_seconds=900, error_code="worker_lost",
                               error_message="m", tenant_id="t1")
    assert fresh is False
    repo.update_progress(job.job_id, 1, 2, tenant_id="t1")                      # heartbeat at +100
    clock.advance(901)
    assert repo.fail_if_stale(job.job_id, status=JobStatus.RUNNING, older_than_seconds=900, error_code="worker_lost",
                              error_message="persa", tenant_id="t1") is True
    got = repo.get(job.job_id, tenant_id="t1")
    assert (got.status, got.error_code, got.error_message) == (JobStatus.FAILED, "worker_lost", "persa")


@pytest.mark.offline
def test_queued_job_expires_by_creation_time_and_running_jobs_are_not_touched_by_the_queued_rule(repo, clock):
    queued, running = _make(repo), _make(repo)
    repo.claim_running(running.job_id, tenant_id="t1")
    clock.advance(4000)
    assert repo.fail_if_stale(running.job_id, status=JobStatus.QUEUED, older_than_seconds=3600, error_code="expired",
                              error_message="m", tenant_id="t1") is False
    assert repo.fail_if_stale(queued.job_id, status=JobStatus.QUEUED, older_than_seconds=3600, error_code="expired",
                              error_message="m", tenant_id="t1") is True
    assert repo.get(running.job_id, tenant_id="t1").status is JobStatus.RUNNING


@pytest.mark.offline
def test_a_queued_job_is_never_failed_by_the_running_rule(repo, clock):
    job = _make(repo)
    clock.advance(10_000)
    assert repo.fail_if_stale(job.job_id, status=JobStatus.RUNNING, older_than_seconds=1, error_code="worker_lost",
                              error_message="m", tenant_id="t1") is False
    assert repo.get(job.job_id, tenant_id="t1").status is JobStatus.QUEUED


@pytest.mark.offline
def test_staleness_only_applies_to_a_non_terminal_status(repo):
    job = _make(repo)
    with pytest.raises(ValueError):
        repo.fail_if_stale(job.job_id, status=JobStatus.SUCCEEDED, older_than_seconds=0, error_code="x",
                           error_message="y", tenant_id="t1")
    with pytest.raises(ValueError):
        repo.fail_if_stale(job.job_id, status=JobStatus.QUEUED, older_than_seconds=-1, error_code="x",
                           error_message="y", tenant_id="t1")


# ----------------------------------------------------------------------------- listing and persistence
@pytest.mark.offline
def test_list_is_tenant_scoped_newest_first_and_limited(repo, clock):
    ids = []
    for _ in range(3):
        ids.append(_make(repo, tenant="t1").job_id)
        clock.advance(1)
    _make(repo, tenant="t2")
    listed = repo.list_jobs(tenant_id="t1")
    assert [j.job_id for j in listed] == list(reversed(ids))
    assert [j.job_id for j in repo.list_jobs(limit=2, tenant_id="t1")] == list(reversed(ids))[:2]


@pytest.mark.offline
@pytest.mark.parametrize("limit", [0, -1, 1001, True, "5"])
def test_list_limit_is_validated(repo, limit):
    with pytest.raises(ValueError):
        repo.list_jobs(limit=limit, tenant_id="t1")


@pytest.mark.offline
def test_status_result_and_error_survive_a_new_repository_instance(clock):
    first = SqliteJobRepository(clock)
    ok, bad = _make(first), _make(first)
    first.claim_running(ok.job_id, tenant_id="t1")
    first.mark_succeeded(ok.job_id, {"total_records": 3}, tenant_id="t1")
    first.mark_failed(bad.job_id, "extraction_failed", "Schema non valido", tenant_id="t1")
    second = SqliteJobRepository()                      # "after a restart": a fresh object on the same database
    a, b = second.get(ok.job_id, tenant_id="t1"), second.get(bad.job_id, tenant_id="t1")
    assert a.status is JobStatus.SUCCEEDED and dict(a.result) == {"total_records": 3}
    assert (b.status, b.error_code, b.error_message) == (JobStatus.FAILED, "extraction_failed", "Schema non valido")


# ----------------------------------------------------------------------------- strict reads
@pytest.mark.offline
@pytest.mark.parametrize("column,value", [("params_json", "{not json"), ("params_json", "[1]"),
                                          ("result_json", "{not json")])
def test_a_corrupt_row_raises_naming_the_job(repo, column, value):
    job = _make(repo)
    with connection() as conn:
        conn.execute(f"UPDATE jobs SET {column} = ? WHERE id = ?", (value, job.job_id))
    with pytest.raises(ValueError, match=job.job_id):
        repo.get(job.job_id, tenant_id="t1")


@pytest.mark.offline
def test_the_table_rejects_an_unknown_status_at_database_level():
    with connection() as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO jobs (id, tenant_id, kind, status, requested_by, params_json, created_at) "
                         "VALUES ('x', 't', 'k', 'bogus', 'r', '{}', 'now')")
