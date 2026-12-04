"""Upload, list, inspect and remove documents. Identity is the `document_id`; the file name is display only."""
from __future__ import annotations

from typing import Annotated, List

from fastapi import APIRouter, File, Response, UploadFile

from api.deps import ActorCtx, Ctx, allow
from api.limits import checked_upload_name
from api.schemas import DocumentDetailOut, DocumentOut, IngestOut
from app.services.auth import Permission
from app.services import ingestion
from app.services.errors import NotFound

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post("", status_code=201, dependencies=[allow(Permission.DOCUMENTS_WRITE)])
def upload_document(ctx: ActorCtx, file: Annotated[UploadFile, File()]) -> IngestOut:
    """Read, chunk, embed and store one file under a fresh `document_id` (the same bytes twice give two ids).
    The owner is the caller. Runs synchronously: embedding a large file takes a while."""
    name = checked_upload_name(file)
    return IngestOut.model_validate(ingestion.ingest_document(ctx, file.file, name))


@router.get("", dependencies=[allow(Permission.READ)])
def list_documents(ctx: Ctx) -> List[DocumentOut]:
    """The live documents of the tenant, oldest upload first. The only tenant-wide listing in the API."""
    return [DocumentOut.model_validate(d) for d in ingestion.list_tenant_documents(ctx)]


@router.get("/{document_id}", dependencies=[allow(Permission.READ)])
def get_document(document_id: str, ctx: Ctx) -> DocumentDetailOut:
    found = ingestion.list_workspace(ctx, [document_id])
    if not found:
        raise NotFound(f"document {document_id!r} not found")
    ref = found[0]
    return DocumentDetailOut(document_id=ref.document_id, name=ref.name, chunks=ref.chunks, pages=len(ref.pages),
                             status=ref.status)


@router.delete("/{document_id}", status_code=204, dependencies=[allow(Permission.DOCUMENTS_DELETE)])
def remove_document(document_id: str, ctx: ActorCtx) -> Response:
    """Deactivate the document's deadlines, delete its chunks, then soft-delete it. Review events stay (audit trail).
    Needs a reviewer, like every other destructive write."""
    ingestion.remove_document(ctx, document_id)
    return Response(status_code=204)

