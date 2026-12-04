"""Automatic routing of documents to a (module, schema): a read-only preview of what the pipeline would do."""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import Ctx, allow
from api.schemas import RouteRef, RoutingDecisionOut, RoutingPlanIn, RoutingPlanOut
from app.services.auth import Permission
from app.services import ingestion
from app.services import routing as routing_service

router = APIRouter(prefix="/routing", tags=["routing"])


@router.post("/plan", dependencies=[allow(Permission.READ)])
def routing_plan(body: RoutingPlanIn, ctx: Ctx) -> RoutingPlanOut:
    """The deterministic route of each live document (rules from `schemas/*.json`). Nothing is stored."""
    ingestion.require_live_documents(ctx, body.document_ids)
    docs = ingestion.list_workspace(ctx, body.document_ids)
    plan = routing_service.plan_routes(docs, body.preferred_module)
    return RoutingPlanOut(decisions=[
        RoutingDecisionOut(
            document_id=document_id, document=d.document, score=d.score, reason=d.reason,
            route=None if d.route is None else RouteRef.of(d.route),
            runner_up=None if d.runner_up is None else RouteRef.of(d.runner_up))
        for document_id, d in plan.items()])
