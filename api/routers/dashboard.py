"""Deadline KPIs. The day arithmetic lives in the service; `today` comes from the context clock."""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import Ctx, allow
from api.schemas import DeadlineOut, KpisOut
from app.services.auth import Permission
from app.services import dashboard as dashboard_service

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/kpis", dependencies=[allow(Permission.READ)])
def kpis(ctx: Ctx) -> KpisOut:
    result = dashboard_service.dashboard_kpis(ctx)
    return KpisOut(active=result.active, overdue=result.overdue, due_soon=result.due_soon,
                   deadlines=[DeadlineOut.model_validate(d) for d in result.deadlines])
