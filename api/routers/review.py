"""Human review of extracted records and the append-only audit trail."""
from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter

from api.deps import ActorCtx, Ctx, allow
from api.schemas import AuditEventOut, ReviewGridIn, ReviewGridOut, ReviewOutcomeOut, ReviewSaveIn
from app.services.auth import Permission
from app.services import ingestion
from app.services import review as review_service

router = APIRouter(tags=["review"])


@router.post("/review/grid", dependencies=[allow(Permission.READ)])
def review_grid(body: ReviewGridIn, ctx: Ctx) -> ReviewGridOut:
    """The current records of one schema as editable rows (the stored extraction plus any saved review) and the
    `version` they were read at."""
    ingestion.require_live_documents(ctx, body.document_ids)
    version = review_service.grid_version(ctx, body.document_ids, body.module_id, body.schema_name)
    rows = review_service.review_rows(ctx, body.document_ids, body.module_id, body.schema_name)
    columns = list(rows[0]) if rows else []
    children = review_service.review_child_grids(ctx, body.document_ids, body.module_id, body.schema_name)
    return ReviewGridOut.model_validate({"version": version, "columns": columns, "rows": rows, "children": children})


@router.put("/review", dependencies=[allow(Permission.REVIEW_WRITE)])
def save_review(body: ReviewSaveIn, ctx: ActorCtx) -> ReviewOutcomeOut:
    """Persist the edited rows. Every changed field gets an audit event (the caller's identity as reviewer, required)
    before the result is written; an unchanged grid writes nothing. 409 `stale_grid` when `version` is no longer the
    current one (reload the grid and redo the edits)."""
    ingestion.require_live_documents(ctx, body.document_ids)
    return ReviewOutcomeOut.model_validate(review_service.save_review_rows(
        ctx, body.document_ids, body.module_id, body.schema_name, body.rows,
        expected_version=body.version, edited_children=body.children))


@router.get("/documents/{document_id}/audit-events", tags=["review"], dependencies=[allow(Permission.AUDIT_READ)])
def audit_events(document_id: str, ctx: Ctx, schema_name: Optional[str] = None,
                 record_key: Optional[str] = None) -> List[AuditEventOut]:
    """Oldest first. Also available after the document was removed; 404 for an id unknown to the tenant."""
    return [AuditEventOut.model_validate(e) for e in
            review_service.list_audit_events(ctx, document_id, schema_name=schema_name, record_key=record_key)]
