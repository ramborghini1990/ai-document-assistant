"""Structured extraction. The model only reads text; the services validate every record and persist per document."""
from __future__ import annotations

from typing import Mapping, Optional, Tuple

from fastapi import APIRouter

from api.deps import Ctx
from api.schemas import ExtractionOut, ManualExtractionIn, PipelineExtractionIn, RouteRef
from app.services import extraction as extraction_service
from app.services.results import ExtractionOutcome

router = APIRouter(prefix="/extraction", tags=["extraction"])


def _outcome(outcome: ExtractionOutcome) -> ExtractionOut:
    return ExtractionOut(
        n_tasks=outcome.n_tasks, total_records=outcome.total_records, errors=dict(outcome.errors),
        changed_routes=[RouteRef.of(r) for r in outcome.changed_routes],
        routed_to={document_id: RouteRef.of(r) for document_id, r in outcome.routed_to.items()})


@router.post("/manual")
def manual_extraction(body: ManualExtractionIn, ctx: Ctx) -> ExtractionOut:
    """Extract one schema from the given documents. A failing document is reported in `errors` and never stops the
    batch. When it would discard reviewed (EDITED) values, `X-Reviewer-ID` is required so the discard is audited."""
    return _outcome(extraction_service.run_manual_extraction(
        ctx, body.document_ids, body.module_id, body.schema_name))


@router.post("/pipeline")
def pipeline_extraction(body: PipelineExtractionIn, ctx: Ctx) -> ExtractionOut:
    """Extract the documents that have no result yet for their route. `routes` is document id -> route or null; pass the
    previous response's `routed_to` back so a changed route evicts (and audits) the results of the old one."""
    routes: Mapping[str, Optional[Tuple[str, str]]] = {
        document_id: None if route is None else route.as_tuple() for document_id, route in body.routes.items()}
    routed_to = {document_id: route.as_tuple() for document_id, route in body.routed_to.items()}
    return _outcome(extraction_service.run_pipeline_extraction(ctx, body.document_ids, routes, routed_to))
