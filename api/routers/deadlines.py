"""The deadline registry of the tenant."""
from __future__ import annotations

from typing import List

from fastapi import APIRouter

from api.deps import ActorCtx, Ctx, allow
from api.schemas import DeadlineOut, DeadlineSyncIn, DeadlineSyncOut, DeadlinesClearedOut
from app.services.auth import Permission
from app.services import dashboard, ingestion
from app.services import deadlines as deadlines_service

router = APIRouter(prefix="/deadlines", tags=["deadlines"])


@router.get("", dependencies=[allow(Permission.READ)])
def list_deadlines(ctx: Ctx) -> List[DeadlineOut]:
    """Active deadlines of the tenant, soonest first."""
    return [DeadlineOut.model_validate(d) for d in dashboard.dashboard_kpis(ctx).deadlines]


@router.post("/sync", dependencies=[allow(Permission.EXTRACTION_RUN)])
def sync_deadlines(body: DeadlineSyncIn, ctx: Ctx) -> DeadlineSyncOut:
    """Mirror the stored records of these documents into the registry and deactivate the stale deadlines of these
    uploads (by upload id only). 409 `stale_grid` when the records keep changing while it runs: repeat it."""
    docs = ingestion.require_live_documents(ctx, body.document_ids)
    return DeadlineSyncOut(live_deadlines=deadlines_service.sync_deadlines(ctx, [d.document_id for d in docs]))


@router.delete("", dependencies=[allow(Permission.DEADLINES_CLEAR)])
def clear_deadlines(ctx: ActorCtx) -> DeadlinesClearedOut:
    """Soft-delete every active deadline of the tenant (the alert log is kept). Needs a reviewer (the audit identity)."""
    return DeadlinesClearedOut(deactivated=deadlines_service.clear_registry(ctx))
