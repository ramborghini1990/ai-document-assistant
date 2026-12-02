"""Upload, list, inspect and remove documents. Identity is the `document_id`; the file name is display only."""
from __future__ import annotations

from pathlib import PurePath
from typing import Annotated, List

from fastapi import APIRouter, File, Response, UploadFile

from api.deps import ActorCtx, Ctx
from api.errors import ApiError
from api.limits import max_upload_bytes, measure
from api.schemas import DocumentDetailOut, DocumentOut, IngestOut
from app.services import ingestion
from app.services.errors import NotFound, UnreadableDocument

router = APIRouter(prefix="/documents", tags=["documents"])


@router.post("", status_code=201)
def upload_document(ctx: ActorCtx, file: Annotated[UploadFile, File()]) -> IngestOut:
    """Read, chunk, embed and store one file under a fresh `document_id` (the same bytes twice give two ids).
    The owner is `X-Reviewer-ID`. Runs synchronously: embedding a large file takes a while."""
    name = PurePath((file.filename or "").replace("\\", "/")).name.strip()
    if not name:
        raise ApiError(422, "validation_error", "Il file non ha un nome.")
    size = measure(file.file, file.size)
    if size > max_upload_bytes():
        raise ApiError(413, "payload_too_large", f"File troppo grande (massimo {max_upload_bytes()} byte).")
    if size == 0:
        raise UnreadableDocument("Il file è vuoto.")
    return IngestOut.model_validate(ingestion.ingest_document(ctx, file.file, name))


@router.get("")
def list_documents(ctx: Ctx) -> List[DocumentOut]:
    """The live documents of the tenant, oldest upload first. The only tenant-wide listing in the API."""
    return [DocumentOut.model_validate(d) for d in ingestion.list_tenant_documents(ctx)]


@router.get("/{document_id}")
def get_document(document_id: str, ctx: Ctx) -> DocumentDetailOut:
    found = ingestion.list_workspace(ctx, [document_id])
    if not found:
        raise NotFound(f"document {document_id!r} not found")
    ref = found[0]
    return DocumentDetailOut(document_id=ref.document_id, name=ref.name, chunks=ref.chunks, pages=len(ref.pages),
                             status=ref.status)


@router.delete("/{document_id}", status_code=204)
def remove_document(document_id: str, ctx: ActorCtx) -> Response:
    """Deactivate the document's deadlines, delete its chunks, then soft-delete it. Review events stay (audit trail).
    Needs `X-Reviewer-ID`, like every other destructive write."""
    ingestion.remove_document(ctx, document_id)
    return Response(status_code=204)

