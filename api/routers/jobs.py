"""Background jobs: submit work and poll it (ADR 0003). The submits answer `202 Accepted` with the job and a `Location`;
`GET /v1/jobs/{job_id}` is the polling endpoint. Jobs are tenant-scoped (another tenant's job is a 404). Every submit
needs a reviewer: it is stored as the job's requester and is the audit identity of the work. The role is checked when
the job is submitted."""
from __future__ import annotations

from typing import Annotated, List, Mapping, Optional, Tuple

from fastapi import APIRouter, File, Query, Request, Response, UploadFile

from api.deps import ActorCtx, Ctx, allow
from api.limits import checked_upload_name
from api.schemas import JobOut, ManualExtractionIn, PipelineExtractionIn
from app.services.auth import Permission
from app.services import jobs as job_service
from app.services.results import JobView

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _accepted(request: Request, response: Response, view: JobView) -> JobOut:
    response.headers["Location"] = request.app.url_path_for("get_job", job_id=view.job.job_id)
    return JobOut.of(view)


@router.post("/ingestion", status_code=202, dependencies=[allow(Permission.DOCUMENTS_WRITE)])
def submit_ingestion_job(request: Request, response: Response, ctx: ActorCtx,
                         file: Annotated[UploadFile, File()]) -> JobOut:
    """Queue the ingestion of one file (same size limit as `POST /v1/documents`). The new `document_id` is in the finished
    job's `ingestion`. The bytes are copied to the staging area before this answers."""
    name = checked_upload_name(file)
    return _accepted(request, response, job_service.submit_ingestion(ctx, file.file, name))


@router.post("/extraction/manual", status_code=202, dependencies=[allow(Permission.EXTRACTION_RUN)])
def submit_manual_extraction_job(request: Request, response: Response, body: ManualExtractionIn,
                                 ctx: ActorCtx) -> JobOut:
    """Queue `POST /v1/extraction/manual`: the same documents, module and schema, run in the background."""
    return _accepted(request, response, job_service.submit_manual_extraction(
        ctx, body.document_ids, body.module_id, body.schema_name))


@router.post("/extraction/pipeline", status_code=202, dependencies=[allow(Permission.EXTRACTION_RUN)])
def submit_pipeline_extraction_job(request: Request, response: Response, body: PipelineExtractionIn,
                                   ctx: ActorCtx) -> JobOut:
    """Queue `POST /v1/extraction/pipeline`. Pass the previous run's `routed_to` back as in the synchronous call; the new
    one is in the finished job's `extraction.routed_to`."""
    routes: Mapping[str, Optional[Tuple[str, str]]] = {
        document_id: None if route is None else route.as_tuple() for document_id, route in body.routes.items()}
    routed_to = {document_id: route.as_tuple() for document_id, route in body.routed_to.items()}
    return _accepted(request, response, job_service.submit_pipeline_extraction(
        ctx, body.document_ids, routes, routed_to))


@router.get("", dependencies=[allow(Permission.READ)])
def list_jobs(ctx: Ctx, limit: Annotated[int, Query(ge=1, le=100)] = 50) -> List[JobOut]:
    """The tenant's jobs, newest first."""
    return [JobOut.of(view) for view in job_service.list_jobs(ctx, limit)]


@router.get("/{job_id}", dependencies=[allow(Permission.READ)])
def get_job(job_id: str, ctx: Ctx) -> JobOut:
    """The job, its progress and (once finished) its result or error. 404 for an unknown id and for another tenant's job."""
    return JobOut.of(job_service.get_job(ctx, job_id))
