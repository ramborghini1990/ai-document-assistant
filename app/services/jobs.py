"""Background jobs (ADR 0003): submission, execution and reading.

A job is one durable row (`repos.jobs`). Submitting validates everything first and only then creates the row, stages the
upload bytes and hands the job id to the queue; nothing is left behind when a request is refused. Running a job claims it
with one compare-and-set, rebuilds the context from the stored row (tenant, requester) and calls the existing service
unchanged: the services keep every rule, this module only moves state around.

Rules that matter:
- No automatic retry: ingestion mints a new `document_id` per run, so a retry would index the file twice. A job that is
  claimed but never finished is failed (`worker_lost`) when someone reads it after `job_stale_seconds` without a heartbeat;
  one that is never claimed is failed (`expired`) after `job_queue_ttl_seconds`.
- `run_job` never raises for a failing job: the failure is the job's state. A known service error keeps its stable code and
  message; anything else is `internal_error` with a generic message and the traceback in the log only.
- Repository writes happen on the thread that runs `run_job` (the pipeline calls its progress callback there).
"""
from __future__ import annotations

import dataclasses
import logging
from typing import Any, BinaryIO, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Type

from app.domain.jobs import JobKind, JobStatus
from app.services import extraction as extraction_service
from app.services import ingestion
from app.services.context import ServiceContext
from app.services.errors import (AccessDenied, AmbiguousDocumentNames, AnswerFailed, AuthenticationFailed,
                                 AuthUnavailable, DeadlineIdConflict, DispatchBlocked, DocumentIdConflict,
                                 ErasureNotConfigured, ExtractionFailed, InvalidRecipient, JobsUnavailable, NoDocuments, NotFound,
                                 QuotaExceeded, ReviewRejected, StaleGrid, UnknownRoute, UnreadableDocument)
from app.services.ports import JobQueue, UploadStaging
from app.services.results import ExtractionOutcome, IngestResult, JobView, Route
from app.storage.protocols import StoredJob

logger = logging.getLogger(__name__)

# (exception type, stable code). The codes are the same strings as the API error table (a test in tests/api keeps them equal).
ERROR_CODES: Tuple[Tuple[Type[BaseException], str], ...] = (
    (NotFound, "not_found"),
    (NoDocuments, "no_documents"),
    (UnreadableDocument, "unreadable_document"),
    (ExtractionFailed, "extraction_failed"),
    (UnknownRoute, "unknown_route"),
    (ReviewRejected, "review_rejected"),
    (InvalidRecipient, "invalid_recipient"),
    (StaleGrid, "stale_grid"),
    (AmbiguousDocumentNames, "ambiguous_document_names"),
    (DocumentIdConflict, "document_id_conflict"),
    (DeadlineIdConflict, "deadline_id_conflict"),
    (DispatchBlocked, "dispatch_blocked"),
    (ErasureNotConfigured, "erasure_not_configured"),
    (AnswerFailed, "answer_failed"),
    (QuotaExceeded, "quota_exceeded"),
    (JobsUnavailable, "queue_unavailable"),
    (AuthenticationFailed, "not_authenticated"),
    (AccessDenied, "access_denied"),
    (AuthUnavailable, "auth_unavailable"),
)
INTERNAL_ERROR = "internal_error"
INTERNAL_MESSAGE = "Errore interno."
QUEUE_UNAVAILABLE = "queue_unavailable"
STAGING_FAILED = "staging_failed"
WORKER_LOST = "worker_lost"
EXPIRED = "expired"

_NOT_CONFIGURED = "I lavori in background non sono configurati."


# ----------------------------------------------------------------------------- submission
def _preflight(ctx: ServiceContext, *, needs_staging: bool) -> Tuple[JobQueue, Optional[UploadStaging]]:
    """Everything that can be refused without looking at the request: a queue (and staging), and a reviewer. The
    reviewer is stored as the requester and becomes the audit identity of the work, so it is never defaulted."""
    if ctx.jobs is None or (needs_staging and ctx.staging is None):
        raise JobsUnavailable(_NOT_CONFIGURED)
    if not ctx.reviewer_id.strip():
        raise ReviewRejected("Revisore non identificato: impossibile avviare il lavoro.")
    return ctx.jobs, ctx.staging


def _discard(staging: Optional[UploadStaging], job: StoredJob) -> None:
    """Best effort: a leftover staged file must never mask the real outcome."""
    if staging is None:
        return
    try:
        staging.delete(job.tenant_id, job.job_id)
    except Exception:  # noqa: BLE001
        logger.warning("staging_cleanup_failed job_id=%s", job.job_id, exc_info=True)


def _fail(ctx: ServiceContext, job: StoredJob, code: str, message: str) -> None:
    try:
        ctx.repos.jobs.mark_failed(job.job_id, code, message, tenant_id=job.tenant_id)
    except Exception:  # noqa: BLE001
        logger.error("job_fail_not_recorded job_id=%s code=%s", job.job_id, code, exc_info=True)


def _create_and_enqueue(ctx: ServiceContext, queue: JobQueue, kind: JobKind, params: Mapping[str, Any], *,
                        staging: Optional[UploadStaging] = None, source: Optional[BinaryIO] = None) -> JobView:
    job = ctx.repos.jobs.create(kind.value, ctx.reviewer_id, params, tenant_id=ctx.tenant_id)
    if source is not None and staging is not None:
        try:
            staging.put(job.tenant_id, job.job_id, source)
        except BaseException:
            _fail(ctx, job, STAGING_FAILED, "Impossibile salvare il file caricato.")
            _discard(staging, job)
            raise
    try:
        queue.enqueue(job.job_id, job.tenant_id)
    except Exception as exc:  # noqa: BLE001 - whatever the queue raises, the job did not start
        logger.error("job_enqueue_failed job_id=%s kind=%s", job.job_id, kind.value, exc_info=True)
        _fail(ctx, job, QUEUE_UNAVAILABLE, "Coda dei lavori non disponibile.")
        _discard(staging, job)
        raise JobsUnavailable("Coda dei lavori non disponibile.") from exc
    return _reload(ctx, job)


def _reload(ctx: ServiceContext, job: StoredJob) -> JobView:
    current = ctx.repos.jobs.get(job.job_id, tenant_id=job.tenant_id)
    if current is None:
        raise NotFound(f"job {job.job_id!r} not found")
    return _view(current)


def submit_ingestion(ctx: ServiceContext, source: BinaryIO, name: str) -> JobView:
    """Queue the ingestion of one uploaded file. The bytes are copied to the staging area now (the caller's stream may be
    closed as soon as this returns). The job result carries the new `document_id`."""
    queue, staging = _preflight(ctx, needs_staging=True)
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty file name")
    return _create_and_enqueue(ctx, queue, JobKind.INGEST_DOCUMENT, {"name": name}, staging=staging, source=source)


def _live_ids(ctx: ServiceContext, document_ids: Sequence[str]) -> List[str]:
    """Ids of the live documents of the tenant among `document_ids`, in order, once each. `NoDocuments` when there is none:
    a job is never created for ids the tenant cannot see."""
    docs = ingestion.require_live_documents(ctx, document_ids)
    return list(dict.fromkeys(d.document_id for d in docs))


def submit_manual_extraction(ctx: ServiceContext, document_ids: Sequence[str], module_id: str,
                             schema_name: str) -> JobView:
    queue, _ = _preflight(ctx, needs_staging=False)
    extraction_service.require_route(module_id, schema_name)
    ids = _live_ids(ctx, document_ids)
    params = {"document_ids": ids, "module_id": module_id, "schema_name": schema_name}
    return _create_and_enqueue(ctx, queue, JobKind.EXTRACT_MANUAL, params)


def submit_pipeline_extraction(ctx: ServiceContext, document_ids: Sequence[str],
                               routes: Mapping[str, Optional[Route]], routed_to: Mapping[str, Route]) -> JobView:
    """Queue `run_pipeline_extraction`. `routed_to` is the caller's bookkeeping from the previous run; the new map comes
    back in the job result."""
    queue, _ = _preflight(ctx, needs_staging=False)
    ids = _live_ids(ctx, document_ids)
    unknown = sorted(i for i in routes if i not in ids)
    if unknown:
        raise ExtractionFailed(f"Documento non presente nel workspace: {', '.join(unknown)}")
    for route in routes.values():
        if route is not None:
            extraction_service.require_route(*route)
    params = {"document_ids": ids,
              "routes": {i: None if r is None else [r[0], r[1]] for i, r in routes.items()},
              "routed_to": {i: [r[0], r[1]] for i, r in routed_to.items()}}
    return _create_and_enqueue(ctx, queue, JobKind.EXTRACT_PIPELINE, params)


# ----------------------------------------------------------------------------- execution
def _classify(exc: BaseException) -> Tuple[str, str, bool]:
    """(code, message, expected). Only an error a service raised on purpose keeps its message."""
    for error_type, code in ERROR_CODES:
        if isinstance(exc, error_type):
            return code, str(exc).strip() or code, True
    return INTERNAL_ERROR, INTERNAL_MESSAGE, False


def _text(job: StoredJob, key: str) -> str:
    value = job.params.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"jobs[{job.job_id}].params.{key} must be a non-empty string")
    return value


def _route(job: StoredJob, where: str, value: Any) -> Route:
    if (not isinstance(value, list) or len(value) != 2 or not all(isinstance(v, str) and v for v in value)):
        raise ValueError(f"jobs[{job.job_id}].params.{where} must be [module_id, schema_name]")
    return (value[0], value[1])


def _ids(job: StoredJob) -> List[str]:
    value = job.params.get("document_ids")
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"jobs[{job.job_id}].params.document_ids must be a list of strings")
    return list(value)


def _mapping(job: StoredJob, key: str) -> Mapping[str, Any]:
    value = job.params.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"jobs[{job.job_id}].params.{key} must be an object")
    return value


def _progress_writer(ctx: ServiceContext, job: StoredJob) -> Callable[[int, int], None]:
    """Progress is advisory (and the heartbeat): a failed write is logged and never fails the job."""

    def write(done: int, total: int) -> None:
        try:
            ctx.repos.jobs.update_progress(job.job_id, done, total, tenant_id=job.tenant_id)
        except Exception:  # noqa: BLE001
            logger.warning("job_progress_not_recorded job_id=%s", job.job_id, exc_info=True)

    return write


def _outcome_dict(outcome: ExtractionOutcome) -> Dict[str, Any]:
    return {"n_tasks": outcome.n_tasks, "total_records": outcome.total_records, "errors": dict(outcome.errors),
            "changed_routes": [[m, s] for m, s in outcome.changed_routes],
            "routed_to": {i: [m, s] for i, (m, s) in outcome.routed_to.items()}}


def _run_ingestion(ctx: ServiceContext, job: StoredJob) -> Dict[str, Any]:
    if ctx.staging is None:
        raise RuntimeError("no upload staging configured for this worker")
    name = _text(job, "name")
    progress = _progress_writer(ctx, job)

    def on_step(fraction: float, label: str) -> None:
        progress(max(0, min(100, round(fraction * 100))), 100)

    with ctx.staging.open(job.tenant_id, job.job_id) as handle:
        done = ingestion.ingest_document(ctx, handle, name, on_step)
    progress(100, 100)
    return {"document_id": done.document_id, "name": done.name, "chunks": done.chunks, "pages": done.pages}


def _run_manual(ctx: ServiceContext, job: StoredJob) -> Dict[str, Any]:
    progress = _progress_writer(ctx, job)

    def on_progress(done: int, total: int, _document: str, _error: Optional[str]) -> None:
        progress(done, total)

    outcome = extraction_service.run_manual_extraction(
        ctx, _ids(job), _text(job, "module_id"), _text(job, "schema_name"), on_progress)
    return _outcome_dict(outcome)


def _run_pipeline(ctx: ServiceContext, job: StoredJob) -> Dict[str, Any]:
    progress = _progress_writer(ctx, job)
    routes: Dict[str, Optional[Route]] = {
        i: None if r is None else _route(job, f"routes.{i}", r) for i, r in _mapping(job, "routes").items()}
    routed_to = {i: _route(job, f"routed_to.{i}", r) for i, r in _mapping(job, "routed_to").items()}

    def on_task(done: int, total: int, _document: str, _schema: str, _error: Optional[str]) -> None:
        progress(done, total)

    return _outcome_dict(extraction_service.run_pipeline_extraction(ctx, _ids(job), routes, routed_to, on_task))


def _execute(ctx: ServiceContext, job: StoredJob) -> Dict[str, Any]:
    kind = JobKind(job.kind)                 # an unknown kind in a stored row is a defect: ValueError -> internal_error
    if kind is JobKind.INGEST_DOCUMENT:
        return _run_ingestion(ctx, job)
    if kind is JobKind.EXTRACT_MANUAL:
        return _run_manual(ctx, job)
    return _run_pipeline(ctx, job)


def run_job(ctx: ServiceContext, job_id: str) -> None:
    """Run one job to a terminal state. `ctx.tenant_id` must be the tenant the job was created for (the queue message
    carries it): another tenant's job is `NotFound` and nothing is touched. A job that was already claimed, finished or
    expired is left alone, so a duplicate delivery runs the work once. A failing job is recorded, never raised."""
    job = ctx.repos.jobs.get(job_id, tenant_id=ctx.tenant_id)
    if job is None:
        raise NotFound(f"job {job_id!r} not found")
    if not ctx.repos.jobs.claim_running(job.job_id, tenant_id=job.tenant_id):
        logger.info("job_not_claimed job_id=%s status=%s", job.job_id, job.status.value)
        return
    run_ctx = dataclasses.replace(ctx, tenant_id=job.tenant_id, user_id=job.requested_by,
                                  reviewer_id=job.requested_by)
    try:
        result = _execute(run_ctx, job)
        if not ctx.repos.jobs.mark_succeeded(job.job_id, result, tenant_id=job.tenant_id):
            logger.error("job_result_lost job_id=%s result=%s", job.job_id, result)   # expired while it was running
    except Exception as exc:  # noqa: BLE001 - the failure is the job's state
        code, message, expected = _classify(exc)
        if expected:
            logger.warning("job_failed job_id=%s kind=%s code=%s", job.job_id, job.kind, code)
        else:
            logger.error("job_failed job_id=%s kind=%s code=%s", job.job_id, job.kind, code, exc_info=True)
        if not ctx.repos.jobs.mark_failed(job.job_id, code, message, tenant_id=job.tenant_id):
            logger.error("job_failure_lost job_id=%s code=%s message=%s", job.job_id, code, message)
    finally:
        _discard(ctx.staging, job)


# ----------------------------------------------------------------------------- reading
def _expire(ctx: ServiceContext, job: StoredJob) -> StoredJob:
    """Fail a job that has outlived its window (checked when somebody looks at it, so no sweeper is needed and the
    check stays inside one tenant). A queued job is only judged by the queue TTL, never by the heartbeat window."""
    if job.status is JobStatus.RUNNING:
        stale = ctx.repos.jobs.fail_if_stale(
            job.job_id, status=JobStatus.RUNNING, older_than_seconds=ctx.job_stale_seconds, error_code=WORKER_LOST,
            error_message="Il lavoro si è interrotto: nessun segnale dal worker.", tenant_id=job.tenant_id)
    elif job.status is JobStatus.QUEUED:
        stale = ctx.repos.jobs.fail_if_stale(
            job.job_id, status=JobStatus.QUEUED, older_than_seconds=ctx.job_queue_ttl_seconds, error_code=EXPIRED,
            error_message="Il lavoro non è stato avviato in tempo ed è scaduto.", tenant_id=job.tenant_id)
    else:
        return job
    if not stale:
        return job
    _discard(ctx.staging, job)
    current = ctx.repos.jobs.get(job.job_id, tenant_id=job.tenant_id)
    return current if current is not None else job


def _require_key(job: StoredJob, key: str) -> Any:
    assert job.result is not None
    if key not in job.result:
        raise ValueError(f"jobs[{job.job_id}].result.{key} is missing")
    return job.result[key]


def _typed(job: StoredJob, key: str, kind: type) -> Any:
    value = _require_key(job, key)
    if isinstance(value, bool) or not isinstance(value, kind):
        raise ValueError(f"jobs[{job.job_id}].result.{key} must be {kind.__name__}")
    return value


def _view(job: StoredJob) -> JobView:
    if job.status is not JobStatus.SUCCEEDED:
        return JobView(job=job)
    if job.result is None:
        raise ValueError(f"jobs[{job.job_id}] succeeded without a result")
    if JobKind(job.kind) is JobKind.INGEST_DOCUMENT:
        return JobView(job=job, ingestion=IngestResult(
            document_id=_typed(job, "document_id", str), name=_typed(job, "name", str),
            chunks=_typed(job, "chunks", int), pages=_typed(job, "pages", int)))
    routed_to = _typed(job, "routed_to", dict)
    changed = _typed(job, "changed_routes", list)
    errors = _typed(job, "errors", dict)
    try:
        outcome = ExtractionOutcome(
            n_tasks=_typed(job, "n_tasks", int), total_records=_typed(job, "total_records", int),
            errors={str(k): str(v) for k, v in errors.items()},
            changed_routes=tuple((m, s) for m, s in changed),
            routed_to={str(i): (r[0], r[1]) for i, r in routed_to.items()})
    except (TypeError, ValueError, IndexError) as exc:
        raise ValueError(f"jobs[{job.job_id}].result is malformed: {exc}") from None
    return JobView(job=job, extraction=outcome)


def get_job(ctx: ServiceContext, job_id: str) -> JobView:
    """The job with its typed result. `NotFound` for an unknown id and for a job of another tenant."""
    job = ctx.repos.jobs.get(job_id, tenant_id=ctx.tenant_id)
    if job is None:
        raise NotFound(f"job {job_id!r} not found")
    return _view(_expire(ctx, job))


def list_jobs(ctx: ServiceContext, limit: int = 50) -> List[JobView]:
    """The tenant's jobs, newest first."""
    return [_view(_expire(ctx, job)) for job in ctx.repos.jobs.list_jobs(limit=limit, tenant_id=ctx.tenant_id)]
