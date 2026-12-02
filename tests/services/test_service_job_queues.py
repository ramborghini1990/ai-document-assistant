"""In-process job queues (ADR 0003): `sync` for tests, `thread` for single-node installs, and backend selection."""
import dataclasses
import io
import threading
from typing import Any, Dict, List

import pytest

from app.config import (get_job_backend, get_job_queue_ttl_seconds, get_job_stale_seconds, get_job_staging_dir)
from app.domain.jobs import JobStatus
from app.services import jobs
from app.services.bootstrap import build_default_context, build_job_queue
from app.services.errors import JobsUnavailable, NotFound
from app.services.job_queues import InlineJobQueue
from app.services.staging import FilesystemStaging
from fakes_support import BytesLoader


def _wired(jctx, *, threaded: bool):
    """`jctx` with an `InlineJobQueue` as its queue. The queue gets the finished context through a provider."""
    holder: List[Any] = []
    queue = InlineJobQueue(lambda: holder[0], threaded=threaded)
    context = dataclasses.replace(jctx, jobs=queue)
    holder.append(context)
    return context, queue


# ----------------------------------------------------------------------------- sync
@pytest.mark.offline
def test_the_sync_queue_runs_the_job_before_enqueue_returns(jctx):
    context, _ = _wired(jctx, threaded=False)
    view = jobs.submit_ingestion(context, io.BytesIO(b"alfa"), "a.txt")
    assert view.job.status is JobStatus.SUCCEEDED and view.ingestion is not None


@pytest.mark.offline
def test_a_failing_job_never_escapes_enqueue(jctx):
    context, _ = _wired(jctx, threaded=False)
    view = jobs.submit_ingestion(context, io.BytesIO(b"ERROR: rotto"), "a.txt")       # the submit itself succeeds
    assert view.job.status is JobStatus.FAILED and view.job.error_code == "unreadable_document"


@pytest.mark.offline
def test_enqueueing_an_unknown_job_is_logged_not_raised(jctx, caplog):
    _, queue = _wired(jctx, threaded=False)
    with caplog.at_level("ERROR", logger="app.services.job_queues"):
        queue.enqueue("00000000-0000-4000-8000-000000000000", "default")
    assert "job_not_runnable" in caplog.text


@pytest.mark.offline
def test_the_job_runs_in_the_tenant_named_by_the_message(jctx):
    context, _ = _wired(jctx, threaded=False)
    other = dataclasses.replace(context, tenant_id="tenant-b")
    view = jobs.submit_ingestion(other, io.BytesIO(b"alfa"), "a.txt")
    assert view.job.tenant_id == "tenant-b" and view.job.status is JobStatus.SUCCEEDED
    assert context.repos.jobs.get(view.job.job_id, tenant_id=context.tenant_id) is None


# ----------------------------------------------------------------------------- thread
class GateLoader(BytesLoader):
    """Holds the job inside the loader until the test opens the gate, and records which thread ran it."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.thread = 0

    def load(self, file: Any, filename: str) -> List[Dict[str, Any]]:
        self.thread = threading.get_ident()
        assert self.gate.wait(10), "the test never opened the gate"
        return super().load(file, filename)


@pytest.mark.offline
def test_the_thread_queue_returns_at_once_and_finishes_on_another_thread(jctx):
    loader = GateLoader()
    context, queue = _wired(dataclasses.replace(jctx, loader=loader), threaded=True)
    try:
        view = jobs.submit_ingestion(context, io.BytesIO(b"alfa"), "a.txt")
        assert view.job.status in (JobStatus.QUEUED, JobStatus.RUNNING)              # not finished: the loader is gated
        loader.gate.set()
    finally:
        queue.shutdown(wait=True)
    done = jobs.get_job(context, view.job.job_id)
    assert done.job.status is JobStatus.SUCCEEDED
    assert loader.thread not in (0, threading.get_ident())


@pytest.mark.offline
def test_a_stopped_thread_queue_refuses_the_job_and_the_submit_fails_it_cleanly(jctx):
    context, queue = _wired(jctx, threaded=True)
    queue.shutdown(wait=True)
    with pytest.raises(JobsUnavailable):
        jobs.submit_ingestion(context, io.BytesIO(b"alfa"), "a.txt")
    (row,) = context.repos.jobs.list_jobs(tenant_id=context.tenant_id)
    assert row.status is JobStatus.FAILED and row.error_code == "queue_unavailable"


@pytest.mark.offline
def test_unknown_job_in_the_thread_queue_does_not_kill_the_pool(jctx):
    context, queue = _wired(jctx, threaded=True)
    try:
        queue.enqueue("00000000-0000-4000-8000-000000000000", "default")
        view = jobs.submit_ingestion(context, io.BytesIO(b"alfa"), "a.txt")
    finally:
        queue.shutdown(wait=True)
    assert jobs.get_job(context, view.job.job_id).job.status is JobStatus.SUCCEEDED


# ----------------------------------------------------------------------------- settings and selection
@pytest.mark.offline
def test_backend_defaults_to_thread_and_reads_the_environment_per_call(monkeypatch):
    monkeypatch.delenv("JOB_BACKEND", raising=False)
    assert get_job_backend() == "thread"
    monkeypatch.setenv("JOB_BACKEND", "sync")
    assert get_job_backend() == "sync"
    monkeypatch.setenv("JOB_BACKEND", "celery")
    assert get_job_backend() == "celery"


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "  ", "rq", "Thread", "celery "])
def test_an_unknown_or_blank_backend_is_an_error_never_a_fallback(monkeypatch, value):
    monkeypatch.setenv("JOB_BACKEND", value)
    with pytest.raises(ValueError, match="JOB_BACKEND"):
        get_job_backend()


@pytest.mark.offline
def test_numeric_settings_have_defaults_and_reject_garbage(monkeypatch):
    monkeypatch.delenv("JOB_STALE_SECONDS", raising=False)
    monkeypatch.delenv("JOB_QUEUE_TTL_SECONDS", raising=False)
    assert (get_job_stale_seconds(), get_job_queue_ttl_seconds()) == (900, 3600)
    monkeypatch.setenv("JOB_STALE_SECONDS", "60")
    assert get_job_stale_seconds() == 60
    for bad in ("", "abc", "0", "-5", "1.5"):
        monkeypatch.setenv("JOB_STALE_SECONDS", bad)
        with pytest.raises(ValueError, match="JOB_STALE_SECONDS"):
            get_job_stale_seconds()


@pytest.mark.offline
def test_the_staging_directory_defaults_under_data_and_can_be_overridden(monkeypatch, tmp_path):
    monkeypatch.delenv("JOB_STAGING_DIR", raising=False)
    default = get_job_staging_dir()
    assert default.parts[-2:] == ("data", "job_staging")
    monkeypatch.setenv("JOB_STAGING_DIR", str(tmp_path / "x"))
    assert get_job_staging_dir() == tmp_path / "x"
    monkeypatch.setenv("JOB_STAGING_DIR", "  ")
    with pytest.raises(ValueError, match="JOB_STAGING_DIR"):
        get_job_staging_dir()


@pytest.mark.offline
def test_build_job_queue_selects_the_in_process_backends_and_rejects_others():
    assert isinstance(build_job_queue("sync", lambda: None), InlineJobQueue)          # type: ignore[arg-type,return-value]
    thread = build_job_queue("thread", lambda: None)                                    # type: ignore[arg-type]
    assert isinstance(thread, InlineJobQueue)
    thread.shutdown(wait=True)                                                          # type: ignore[attr-defined]
    with pytest.raises(ValueError):
        build_job_queue("rq", lambda: None)                                             # type: ignore[arg-type]


@pytest.mark.offline
def test_celery_without_the_worker_package_is_a_clear_error_not_a_fallback(monkeypatch):
    import app.services.bootstrap as bootstrap

    def missing(name: str) -> Any:
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    monkeypatch.setattr(bootstrap.importlib, "import_module", missing)
    with pytest.raises(RuntimeError, match="JOB_BACKEND=celery"):
        build_job_queue("celery", lambda: None)                                         # type: ignore[arg-type]


@pytest.mark.offline
def test_the_default_context_wires_queue_staging_and_timeouts_from_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("JOB_BACKEND", "sync")
    monkeypatch.setenv("JOB_STAGING_DIR", str(tmp_path / "stage"))
    monkeypatch.setenv("JOB_STALE_SECONDS", "120")
    monkeypatch.setenv("JOB_QUEUE_TTL_SECONDS", "240")
    context = build_default_context()
    assert isinstance(context.jobs, InlineJobQueue)
    assert isinstance(context.staging, FilesystemStaging)
    assert (context.job_stale_seconds, context.job_queue_ttl_seconds) == (120, 240)
    assert context.repos.jobs is not None


@pytest.mark.offline
def test_a_bad_backend_stops_the_context_from_being_built(monkeypatch):
    monkeypatch.setenv("JOB_BACKEND", "bogus")
    with pytest.raises(ValueError, match="JOB_BACKEND"):
        build_default_context()


@pytest.mark.offline
def test_run_job_through_the_queue_message_cannot_cross_tenants(jctx):
    context, queue = _wired(jctx, threaded=False)
    view = jobs.submit_ingestion(context, io.BytesIO(b"x"), "a.txt")                  # default tenant, already run
    with pytest.raises(NotFound):
        jobs.run_job(dataclasses.replace(context, tenant_id="tenant-b"), view.job.job_id)
