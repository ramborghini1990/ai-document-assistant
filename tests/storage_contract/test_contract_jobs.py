"""Jobs (ADR 0003): compare-and-set transitions on every backend."""
import threading

import pytest

from app.domain.jobs import JobStatus


def _job(backend, tenant="a"):
    return backend.repos.jobs.create("kind", "rev", {"name": "à.pdf", "n": [1]}, tenant_id=tenant).job_id


def _get(backend, job_id):
    return backend.repos.jobs.get(job_id, tenant_id="a")


@pytest.mark.offline
def test_a_job_round_trips(backend):
    created = backend.repos.jobs.create("kind", "rev", {"name": "à.pdf", "n": [1]}, tenant_id="a")
    assert _get(backend, created.job_id) == created and created.status is JobStatus.QUEUED


@pytest.mark.offline
def test_claim_is_compare_and_set(backend):
    job = _job(backend)
    assert backend.repos.jobs.claim_running(job, tenant_id="a") is True
    assert backend.repos.jobs.claim_running(job, tenant_id="a") is False
    assert backend.repos.jobs.claim_running("sconosciuto", tenant_id="a") is False


@pytest.mark.offline
def test_concurrent_claims_have_exactly_one_winner(backend):
    job = _job(backend)
    barrier = threading.Barrier(8)
    won, failures = [], []

    def claim():
        try:
            barrier.wait(timeout=30)
            won.append(backend.repos.jobs.claim_running(job, tenant_id="a"))
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
            failures.append(exc)

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failures == [] and sorted(won) == [False] * 7 + [True]


@pytest.mark.offline
@pytest.mark.parametrize("finish", ["succeed", "fail"])
def test_a_terminal_job_never_changes(backend, finish):
    job = _job(backend)
    jobs = backend.repos.jobs
    jobs.claim_running(job, tenant_id="a")
    if finish == "succeed":
        assert jobs.mark_succeeded(job, {"ok": 1}, tenant_id="a") is True
    else:
        assert jobs.mark_failed(job, "c", "m", tenant_id="a") is True
    before = _get(backend, job)
    backend.clock.advance(10_000)
    assert jobs.claim_running(job, tenant_id="a") is False
    assert jobs.update_progress(job, 1, 2, tenant_id="a") is False
    assert jobs.mark_succeeded(job, {"ok": 2}, tenant_id="a") is False
    assert jobs.mark_failed(job, "x", "y", tenant_id="a") is False
    for status in (JobStatus.QUEUED, JobStatus.RUNNING):
        assert jobs.fail_if_stale(job, status=status, older_than_seconds=0, error_code="e", error_message="m",
                                  tenant_id="a") is False
    assert _get(backend, job) == before


@pytest.mark.offline
def test_success_requires_a_running_job(backend):
    job = _job(backend)
    assert backend.repos.jobs.mark_succeeded(job, {}, tenant_id="a") is False
    assert _get(backend, job).status is JobStatus.QUEUED


@pytest.mark.offline
def test_progress_only_while_running_and_never_backwards(backend):
    job = _job(backend)
    jobs = backend.repos.jobs
    assert jobs.update_progress(job, 1, 3, tenant_id="a") is False
    jobs.claim_running(job, tenant_id="a")
    assert jobs.update_progress(job, 2, 3, tenant_id="a") is True
    assert jobs.update_progress(job, 1, 3, tenant_id="a") is False
    assert (_get(backend, job).progress_done, _get(backend, job).progress_total) == (2, 3)


@pytest.mark.offline
def test_staleness_is_measured_with_the_injected_clock(backend):
    queued, running = _job(backend), _job(backend)
    jobs = backend.repos.jobs
    jobs.claim_running(running, tenant_id="a")

    def stale(job, status, seconds):
        return jobs.fail_if_stale(job, status=status, older_than_seconds=seconds, error_code="lost",
                                  error_message="m", tenant_id="a")

    backend.clock.advance(100)
    assert stale(queued, JobStatus.QUEUED, 100) is False and stale(running, JobStatus.RUNNING, 100) is False
    assert jobs.update_progress(running, 0, 1, tenant_id="a") is True                  # heartbeat
    backend.clock.advance(1)
    assert stale(queued, JobStatus.RUNNING, 0) is False                                # wrong status
    assert stale(queued, JobStatus.QUEUED, 100) is True
    assert stale(running, JobStatus.RUNNING, 100) is False
    backend.clock.advance(100)
    assert stale(running, JobStatus.RUNNING, 100) is True and _get(backend, running).error_code == "lost"


@pytest.mark.offline
def test_jobs_list_newest_first_with_ties_in_reverse_insertion_order(backend):
    first, second = _job(backend), _job(backend)
    backend.clock.advance(1)
    third = _job(backend)
    assert [j.job_id for j in backend.repos.jobs.list_jobs(tenant_id="a")] == [third, second, first]
    assert [j.job_id for j in backend.repos.jobs.list_jobs(limit=1, tenant_id="a")] == [third]


@pytest.mark.offline
def test_a_corrupt_job_row_raises_naming_the_job(backend):
    job = _job(backend)
    backend.sql("UPDATE jobs SET params_json = ?", ("[1]",))
    with pytest.raises(ValueError, match=job):
        _get(backend, job)


@pytest.mark.offline
def test_the_database_rejects_an_unknown_status(backend):
    job = _job(backend)
    with pytest.raises(backend.database_error):
        backend.sql("UPDATE jobs SET status = ? WHERE id = ?", ("paused", job))
