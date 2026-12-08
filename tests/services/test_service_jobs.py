"""Background jobs as a use-case (ADR 0003): submit validates first, `run_job` runs the existing services unchanged,
state and errors are stored, and every "never guess" rule leaves no job, no staged file and no work behind."""
import dataclasses
import inspect
import io
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import List

import pytest

from app.domain.jobs import JobStatus
from app.services import errors as service_errors
from app.services import extraction as extraction_service
from app.services import ingestion, jobs
from app.services.errors import (ExtractionFailed, JobsUnavailable, NoDocuments, NotFound, ReviewRejected)
from app.storage.connection import connection
from app.storage.factory import build_sqlite_repositories
from svc_support import MODULE, ROUTE, SCHEMA

T0 = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)


def _job_rows() -> int:
    with connection() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])


def _staged_files(tmp_path) -> List[str]:
    return [str(p) for p in (tmp_path / "staging").rglob("*.bin")] if (tmp_path / "staging").exists() else []


def _docs(upload, *names: str) -> List[str]:
    return [upload(name, f"testo di {name}").document_id for name in names]


def _done(ctx, view):
    return jobs.get_job(ctx, view.job.job_id)


# ----------------------------------------------------------------------------- ingestion jobs
@pytest.mark.offline
def test_submit_ingestion_creates_a_queued_job_stages_the_bytes_and_enqueues_once(jctx, queue, staging):
    view = jobs.submit_ingestion(jctx, io.BytesIO(b"alfa beta"), "a.txt")
    job = view.job
    assert job.status is JobStatus.QUEUED and job.kind == "ingest_document"
    assert job.requested_by == jctx.reviewer_id
    assert dict(job.params) == {"name": "a.txt"}                          # ids and names only, never bytes
    assert queue.enqueued == [(job.job_id, job.tenant_id)]
    with staging.open(job.tenant_id, job.job_id) as handle:
        assert handle.read() == b"alfa beta"
    assert (view.ingestion, view.extraction) == (None, None)


@pytest.mark.offline
def test_ingest_job_result_matches_a_direct_ingest_and_cleans_up(jctx, queue, staging, fakes):
    direct = ingestion.ingest_document(jctx, io.BytesIO(b"alfa beta gamma"), "direct.txt")
    view = jobs.submit_ingestion(jctx, io.BytesIO(b"alfa beta gamma"), "queued.txt")
    queue.run_next()
    done = _done(jctx, view)
    assert done.job.status is JobStatus.SUCCEEDED
    assert done.ingestion is not None
    assert (done.ingestion.chunks, done.ingestion.pages) == (direct.chunks, direct.pages)
    assert done.ingestion.name == "queued.txt" and done.ingestion.document_id != direct.document_id
    assert (done.job.progress_done, done.job.progress_total) == (100, 100)
    stored = jctx.repos.documents.get(done.ingestion.document_id, tenant_id=jctx.tenant_id)
    assert stored is not None and stored.user_id == jctx.reviewer_id and stored.filename == "queued.txt"
    assert fakes.index.count_chunks(done.ingestion.document_id) == done.ingestion.chunks
    with pytest.raises(NotFound):
        staging.open(done.job.tenant_id, done.job.job_id)               # the staged bytes are gone


@pytest.mark.offline
def test_an_unreadable_file_fails_the_job_with_its_code_and_persists_nothing(jctx, queue, staging, fakes, tmp_path):
    view = jobs.submit_ingestion(jctx, io.BytesIO(b"ERROR: file rotto"), "rotto.txt")
    queue.run_next()
    done = _done(jctx, view)
    assert done.job.status is JobStatus.FAILED and done.job.error_code == "unreadable_document"
    assert "file rotto" in (done.job.error_message or "")
    assert ingestion.list_tenant_documents(jctx) == [] and fakes.index.chunks == []
    assert _staged_files(tmp_path) == []
    assert done.ingestion is None


@pytest.mark.offline
def test_an_unexpected_error_is_generic_in_the_job_and_complete_in_the_log(jctx, queue, fakes, caplog, tmp_path):
    fakes.embedder.fail = True
    view = jobs.submit_ingestion(jctx, io.BytesIO(b"alfa"), "a.txt")
    with caplog.at_level("ERROR", logger="app.services.jobs"):
        queue.run_next()
    done = _done(jctx, view)
    assert done.job.status is JobStatus.FAILED and done.job.error_code == "internal_error"
    assert done.job.error_message == "Errore interno."                    # never the exception text
    assert "embedding service down" in caplog.text and "Traceback" in caplog.text
    assert ingestion.list_tenant_documents(jctx) == [] and _staged_files(tmp_path) == []


@pytest.mark.offline
def test_a_blank_file_name_is_refused_before_any_job_exists(jctx, queue, tmp_path):
    with pytest.raises(ValueError):
        jobs.submit_ingestion(jctx, io.BytesIO(b"x"), "   ")
    assert _job_rows() == 0 and queue.enqueued == [] and _staged_files(tmp_path) == []


# ----------------------------------------------------------------------------- extraction jobs
@pytest.mark.offline
def test_manual_extraction_job_stores_what_the_direct_call_stores(jctx, queue, upload):
    ids = _docs(upload, "a.pdf", "b.pdf")
    direct = extraction_service.run_manual_extraction(jctx, ids, MODULE, SCHEMA)
    expected = extraction_service.load_payload(jctx, ids)
    view = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    assert dict(view.job.params) == {"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA}
    queue.run_next()
    done = _done(jctx, view)
    assert done.job.status is JobStatus.SUCCEEDED and done.extraction is not None
    out = done.extraction
    assert (out.n_tasks, out.total_records, dict(out.errors), out.changed_routes) == (
        direct.n_tasks, direct.total_records, dict(direct.errors), direct.changed_routes)
    assert extraction_service.load_payload(jctx, ids) == expected
    assert (done.job.progress_done, done.job.progress_total) == (2, 2)


@pytest.mark.offline
def test_a_failing_document_is_reported_in_the_result_and_the_job_still_succeeds(jctx, queue, upload, fakes):
    ids = _docs(upload, "a.pdf", "b.pdf")
    fakes.extractor.fail_for["a.pdf"] = "modello non raggiungibile"
    view = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    queue.run_next()
    done = _done(jctx, view)
    assert done.job.status is JobStatus.SUCCEEDED and done.extraction is not None
    assert dict(done.extraction.errors) == {"a.pdf": "modello non raggiungibile"}
    assert done.extraction.total_records == 1


@pytest.mark.offline
def test_pipeline_job_returns_the_routed_to_map_for_the_caller_to_keep(jctx, queue, upload):
    ids = _docs(upload, "a.pdf", "b.pdf")
    view = jobs.submit_pipeline_extraction(jctx, ids, {ids[0]: ROUTE, ids[1]: ROUTE}, {})
    assert dict(view.job.params)["routes"] == {ids[0]: [MODULE, SCHEMA], ids[1]: [MODULE, SCHEMA]}
    queue.run_next()
    done = _done(jctx, view)
    assert done.job.status is JobStatus.SUCCEEDED and done.extraction is not None
    assert dict(done.extraction.routed_to) == {ids[0]: ROUTE, ids[1]: ROUTE}
    assert done.extraction.total_records == 2 and done.extraction.n_tasks == 2


@pytest.mark.offline
def test_pipeline_job_with_an_excluded_document_matches_the_direct_call(jctx, queue, upload):
    ids = _docs(upload, "a.pdf", "b.pdf")
    view = jobs.submit_pipeline_extraction(jctx, ids, {ids[0]: ROUTE, ids[1]: None}, {})
    queue.run_next()
    done = _done(jctx, view)
    assert done.extraction is not None
    assert done.extraction.n_tasks == 1 and dict(done.extraction.routed_to) == {ids[0]: ROUTE}


@pytest.mark.offline
def test_job_rows_are_written_on_the_thread_that_runs_the_job(jctx, queue, upload, monkeypatch):
    from app.storage.sqlite_extractions import SqliteExtractionRepository
    from app.storage.sqlite_jobs import SqliteJobRepository
    seen = []

    def spy(cls, name):
        original = getattr(cls, name)

        def wrapper(self, *args, **kwargs):
            seen.append((name, threading.get_ident()))
            return original(self, *args, **kwargs)
        monkeypatch.setattr(cls, name, wrapper)

    spy(SqliteJobRepository, "update_progress")
    spy(SqliteJobRepository, "mark_succeeded")
    spy(SqliteExtractionRepository, "replace_results")
    ids = _docs(upload, "a.pdf", "b.pdf", "c.pdf")
    jobs.submit_pipeline_extraction(jctx, ids, {i: ROUTE for i in ids}, {})
    queue.run_next()
    assert {name for name, _ in seen} == {"update_progress", "mark_succeeded", "replace_results"}
    assert {ident for _, ident in seen} == {threading.get_ident()}


# ----------------------------------------------------------------------------- submit refusals: nothing is created
@pytest.mark.offline
def test_without_a_queue_nothing_is_created(jctx, upload, tmp_path):
    ids = _docs(upload, "a.pdf")
    bare = dataclasses.replace(jctx, jobs=None)
    with pytest.raises(JobsUnavailable):
        jobs.submit_manual_extraction(bare, ids, MODULE, SCHEMA)
    with pytest.raises(JobsUnavailable):
        jobs.submit_ingestion(bare, io.BytesIO(b"x"), "a.txt")
    assert _job_rows() == 0 and _staged_files(tmp_path) == []


@pytest.mark.offline
def test_an_ingestion_without_staging_is_refused_but_an_extraction_does_not_need_it(jctx, upload, queue):
    ids = _docs(upload, "a.pdf")
    no_staging = dataclasses.replace(jctx, staging=None)
    with pytest.raises(JobsUnavailable):
        jobs.submit_ingestion(no_staging, io.BytesIO(b"x"), "a.txt")
    assert _job_rows() == 0
    assert jobs.submit_manual_extraction(no_staging, ids, MODULE, SCHEMA).job.status is JobStatus.QUEUED


@pytest.mark.offline
@pytest.mark.parametrize("reviewer", ["", "   "])
def test_a_blank_reviewer_is_refused_before_anything_is_created(jctx, queue, upload, tmp_path, reviewer):
    ids = _docs(upload, "a.pdf")
    anonymous = dataclasses.replace(jctx, reviewer_id=reviewer, user_id=reviewer)
    with pytest.raises(ReviewRejected):
        jobs.submit_manual_extraction(anonymous, ids, MODULE, SCHEMA)
    with pytest.raises(ReviewRejected):
        jobs.submit_pipeline_extraction(anonymous, ids, {ids[0]: ROUTE}, {})
    with pytest.raises(ReviewRejected):
        jobs.submit_ingestion(anonymous, io.BytesIO(b"x"), "a.txt")
    assert _job_rows() == 0 and queue.enqueued == [] and _staged_files(tmp_path) == []


@pytest.mark.offline
@pytest.mark.parametrize("module_id,schema_name", [("nessun_modulo", SCHEMA), (MODULE, "nessuno_schema")])
def test_an_unknown_route_is_refused_with_no_job(jctx, queue, upload, module_id, schema_name):
    ids = _docs(upload, "a.pdf")
    with pytest.raises(ExtractionFailed):
        jobs.submit_manual_extraction(jctx, ids, module_id, schema_name)
    with pytest.raises(ExtractionFailed):
        jobs.submit_pipeline_extraction(jctx, ids, {ids[0]: (module_id, schema_name)}, {})
    assert _job_rows() == 0 and queue.enqueued == []


@pytest.mark.offline
def test_a_route_for_a_document_outside_the_workspace_is_refused_with_no_job(jctx, queue, upload):
    ids = _docs(upload, "a.pdf")
    stranger = str(uuid.uuid4())
    with pytest.raises(ExtractionFailed, match=stranger):
        jobs.submit_pipeline_extraction(jctx, ids, {ids[0]: ROUTE, stranger: ROUTE}, {})
    assert _job_rows() == 0 and queue.enqueued == []


@pytest.mark.offline
def test_empty_removed_and_foreign_document_ids_are_no_documents_and_no_job(jctx, queue, upload):
    ids = _docs(upload, "a.pdf", "b.pdf")
    ingestion.remove_document(jctx, ids[1])
    foreign = dataclasses.replace(jctx, tenant_id="tenant-b")
    for bad in ([], [str(uuid.uuid4())], [ids[1]]):
        with pytest.raises(NoDocuments):
            jobs.submit_manual_extraction(jctx, bad, MODULE, SCHEMA)
        with pytest.raises(NoDocuments):
            jobs.submit_pipeline_extraction(jctx, bad, {}, {})
    with pytest.raises(NoDocuments):
        jobs.submit_manual_extraction(foreign, [ids[0]], MODULE, SCHEMA)       # another tenant's id is "unknown"
    assert _job_rows() == 0 and queue.enqueued == []


@pytest.mark.offline
def test_only_live_documents_are_stored_in_the_job_params(jctx, upload):
    ids = _docs(upload, "a.pdf", "b.pdf")
    ingestion.remove_document(jctx, ids[1])
    view = jobs.submit_manual_extraction(jctx, [ids[0], ids[1], ids[0]], MODULE, SCHEMA)
    assert dict(view.job.params)["document_ids"] == [ids[0]]


@pytest.mark.offline
@pytest.mark.parametrize("failure", [RuntimeError("redis connection refused"), JobsUnavailable("broker giù")])
def test_a_queue_that_refuses_the_job_fails_it_and_removes_the_staged_file(jctx, queue, tmp_path, failure):
    queue.fail_with = failure
    with pytest.raises(JobsUnavailable):
        jobs.submit_ingestion(jctx, io.BytesIO(b"x"), "a.txt")
    (row,) = jctx.repos.jobs.list_jobs(tenant_id=jctx.tenant_id)
    assert row.status is JobStatus.FAILED and row.error_code == "queue_unavailable"
    assert "redis" not in (row.error_message or "") and "broker" not in (row.error_message or "")
    assert _staged_files(tmp_path) == []


@pytest.mark.offline
def test_a_staging_failure_fails_the_job_and_enqueues_nothing(jctx, queue, staging, monkeypatch):
    def broken_put(tenant_id, job_id, source):
        raise OSError("disk full")
    monkeypatch.setattr(staging, "put", broken_put)
    with pytest.raises(OSError):
        jobs.submit_ingestion(jctx, io.BytesIO(b"x"), "a.txt")
    (row,) = jctx.repos.jobs.list_jobs(tenant_id=jctx.tenant_id)
    assert row.status is JobStatus.FAILED and row.error_code == "staging_failed"
    assert queue.enqueued == []


# ----------------------------------------------------------------------------- run_job guards
@pytest.mark.offline
def test_run_job_with_another_tenant_is_not_found_and_touches_nothing(jctx, queue, upload, fakes):
    ids = _docs(upload, "a.pdf")
    view = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    with pytest.raises(NotFound):
        jobs.run_job(dataclasses.replace(jctx, tenant_id="tenant-b"), view.job.job_id)
    assert jctx.repos.jobs.get(view.job.job_id, tenant_id=jctx.tenant_id).status is JobStatus.QUEUED
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_run_job_with_an_unknown_id_is_not_found(jctx):
    with pytest.raises(NotFound):
        jobs.run_job(jctx, str(uuid.uuid4()))


@pytest.mark.offline
def test_a_duplicate_delivery_runs_the_work_once(jctx, queue, upload, fakes):
    ids = _docs(upload, "a.pdf", "b.pdf")
    view = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    queue.run_next()
    calls = list(fakes.extractor.calls)
    jobs.run_job(jctx, view.job.job_id)                                   # redelivered by the broker
    assert fakes.extractor.calls == calls and len(calls) == 2
    assert _done(jctx, view).job.status is JobStatus.SUCCEEDED


@pytest.mark.offline
def test_a_terminal_job_is_never_rerun_or_changed(jctx, queue):
    view = jobs.submit_ingestion(jctx, io.BytesIO(b"ERROR: x"), "a.txt")
    queue.run_next()
    first = _done(jctx, view).job
    jobs.run_job(jctx, view.job.job_id)
    assert _done(jctx, view).job == first and first.status is JobStatus.FAILED


@pytest.mark.offline
def test_a_stored_job_of_an_unknown_kind_fails_without_running_anything(jctx, fakes):
    row = jctx.repos.jobs.create("dispatch_alerts", jctx.reviewer_id, {}, tenant_id=jctx.tenant_id)
    jobs.run_job(jctx, row.job_id)
    got = jctx.repos.jobs.get(row.job_id, tenant_id=jctx.tenant_id)
    assert got.status is JobStatus.FAILED and got.error_code == "internal_error"
    assert fakes.extractor.calls == []


@pytest.mark.offline
def test_the_job_runs_as_its_requester_in_its_own_tenant(jctx, queue, upload):
    other = dataclasses.replace(jctx, tenant_id="tenant-b")
    view = jobs.submit_ingestion(other, io.BytesIO(b"alfa"), "t.txt")
    assert view.job.tenant_id == "tenant-b"
    queue.run_next()                                                      # the queue replays it with the message tenant
    done = jobs.get_job(other, view.job.job_id)
    assert done.ingestion is not None
    assert jctx.repos.documents.get(done.ingestion.document_id, tenant_id="tenant-b") is not None
    assert jctx.repos.documents.get(done.ingestion.document_id, tenant_id=jctx.tenant_id) is None


# ----------------------------------------------------------------------------- reading
@pytest.mark.offline
def test_get_job_of_another_tenant_or_unknown_is_not_found(jctx, upload):
    ids = _docs(upload, "a.pdf")
    view = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    with pytest.raises(NotFound):
        jobs.get_job(dataclasses.replace(jctx, tenant_id="tenant-b"), view.job.job_id)
    with pytest.raises(NotFound):
        jobs.get_job(jctx, "non-un-uuid")


@pytest.mark.offline
def test_list_jobs_is_tenant_scoped_and_newest_first(jctx, upload):
    ids = _docs(upload, "a.pdf")
    first = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    second = jobs.submit_manual_extraction(jctx, ids, MODULE, SCHEMA)
    mine = [v.job.job_id for v in jobs.list_jobs(jctx)]
    assert mine == [second.job.job_id, first.job.job_id]
    assert jobs.list_jobs(dataclasses.replace(jctx, tenant_id="tenant-b")) == []


@pytest.mark.offline
def test_a_succeeded_job_without_a_result_is_a_corrupt_row_not_a_guess(jctx):
    row = jctx.repos.jobs.create("ingest_document", jctx.reviewer_id, {"name": "a"}, tenant_id=jctx.tenant_id)
    jctx.repos.jobs.claim_running(row.job_id, tenant_id=jctx.tenant_id)
    jctx.repos.jobs.mark_succeeded(row.job_id, {}, tenant_id=jctx.tenant_id)
    with pytest.raises(ValueError, match=row.job_id):
        jobs.get_job(jctx, row.job_id)


# ----------------------------------------------------------------------------- expiry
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
def tctx(jctx, queue, clock):
    context = dataclasses.replace(jctx, repos=build_sqlite_repositories(clock))
    queue.bind(context)
    return context


@pytest.mark.offline
def test_a_running_job_without_a_heartbeat_becomes_worker_lost_on_read(tctx, upload, clock):
    ids = _docs(upload, "a.pdf")
    view = jobs.submit_manual_extraction(tctx, ids, MODULE, SCHEMA)
    tctx.repos.jobs.claim_running(view.job.job_id, tenant_id=tctx.tenant_id)      # a worker took it, then died
    clock.advance(tctx.job_stale_seconds - 1)
    assert _done(tctx, view).job.status is JobStatus.RUNNING
    clock.advance(2)
    lost = _done(tctx, view).job
    assert (lost.status, lost.error_code) == (JobStatus.FAILED, "worker_lost")
    assert lost.error_message


@pytest.mark.offline
def test_progress_keeps_a_running_job_alive(tctx, upload, clock):
    ids = _docs(upload, "a.pdf")
    view = jobs.submit_manual_extraction(tctx, ids, MODULE, SCHEMA)
    tctx.repos.jobs.claim_running(view.job.job_id, tenant_id=tctx.tenant_id)
    clock.advance(tctx.job_stale_seconds - 10)
    tctx.repos.jobs.update_progress(view.job.job_id, 1, 3, tenant_id=tctx.tenant_id)
    clock.advance(tctx.job_stale_seconds - 10)
    assert _done(tctx, view).job.status is JobStatus.RUNNING


@pytest.mark.offline
def test_a_queued_job_is_not_failed_by_the_heartbeat_window_only_by_the_queue_ttl(tctx, staging, clock):
    view = jobs.submit_ingestion(tctx, io.BytesIO(b"x"), "a.txt")
    job = view.job
    clock.advance(tctx.job_stale_seconds + 1)
    assert _done(tctx, view).job.status is JobStatus.QUEUED                       # waiting in a busy queue is normal
    clock.advance(tctx.job_queue_ttl_seconds)
    expired = _done(tctx, view).job
    assert (expired.status, expired.error_code) == (JobStatus.FAILED, "expired")
    with pytest.raises(NotFound):
        staging.open(job.tenant_id, job.job_id)                                   # its staged bytes are gone


@pytest.mark.offline
def test_a_late_worker_cannot_revive_an_expired_job(tctx, queue, upload, clock, fakes):
    ids = _docs(upload, "a.pdf")
    view = jobs.submit_manual_extraction(tctx, ids, MODULE, SCHEMA)
    clock.advance(tctx.job_queue_ttl_seconds + 1)
    assert _done(tctx, view).job.error_code == "expired"
    queue.run_next()
    assert fakes.extractor.calls == []
    assert _done(tctx, view).job.status is JobStatus.FAILED


@pytest.mark.offline
def test_listing_also_applies_expiry(tctx, upload, clock):
    ids = _docs(upload, "a.pdf")
    jobs.submit_manual_extraction(tctx, ids, MODULE, SCHEMA)
    clock.advance(tctx.job_queue_ttl_seconds + 1)
    assert [v.job.error_code for v in jobs.list_jobs(tctx)] == ["expired"]


# ----------------------------------------------------------------------------- the error table
@pytest.mark.offline
def test_every_service_error_has_a_job_error_code():
    classes = {c for _, c in inspect.getmembers(service_errors, inspect.isclass)
               if issubclass(c, service_errors.ServiceError) and c is not service_errors.ServiceError}
    coded = {error_type for error_type, _ in jobs.ERROR_CODES}
    assert classes <= coded
    assert {service_errors.NotFound, service_errors.DocumentIdConflict, service_errors.DeadlineIdConflict} <= coded
    codes = [code for _, code in jobs.ERROR_CODES]
    assert len(codes) == len(set(codes)) and "internal_error" not in codes
