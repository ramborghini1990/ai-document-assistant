"""Alert recipients, channel status and dispatch. Recipients, deadlines and the alert log are the caller's tenant's;
the SMTP and SMS accounts, and so the channel status, belong to the installation (ADR 0007)."""
from __future__ import annotations

from typing import List

from fastapi import APIRouter, Response

from api.deps import ActorCtx, Ctx
from api.errors import ApiError
from api.schemas import (ChannelStatusOut, DispatchOut, ReadinessOut, RecipientIn, RecipientOut,
                         RecipientsClearedOut)
from app.services import alerts as alerts_service
from app.services.context import ServiceContext
from app.services.errors import NotFound

router = APIRouter(prefix="/alerts", tags=["alerts"])


def _recipients(ctx: ServiceContext) -> List[RecipientOut]:
    return [RecipientOut.model_validate(r) for r in alerts_service.list_recipients(ctx)]


@router.get("/channels")
def channels(ctx: Ctx) -> List[ChannelStatusOut]:
    """Which channels can really send and which settings are missing (names only, never values)."""
    return [ChannelStatusOut.model_validate(c) for c in alerts_service.notifier_status()]


@router.get("/recipients")
def list_recipients(ctx: Ctx) -> List[RecipientOut]:
    return _recipients(ctx)


@router.post("/recipients", status_code=201)
def add_recipient(body: RecipientIn, ctx: ActorCtx) -> List[RecipientOut]:
    """Register (or reactivate) a recipient; returns the active recipients."""
    alerts_service.add_recipient(ctx, body.channel, body.address)
    return _recipients(ctx)


@router.delete("/recipients/{recipient_id}", status_code=204)
def remove_recipient(recipient_id: str, ctx: ActorCtx) -> Response:
    if not alerts_service.remove_recipient(ctx, recipient_id):
        raise NotFound(f"recipient {recipient_id!r} not found")
    return Response(status_code=204)


@router.delete("/recipients")
def clear_recipients(ctx: ActorCtx) -> RecipientsClearedOut:
    return RecipientsClearedOut(deactivated=alerts_service.clear_recipients(ctx))


@router.get("/readiness")
def readiness(ctx: Ctx) -> ReadinessOut:
    """Why a real dispatch would (not) send anything. Sends and writes nothing."""
    return ReadinessOut.model_validate(alerts_service.readiness(ctx))


@router.post("/dispatch")
def dispatch(ctx: Ctx, dry_run: bool = True) -> DispatchOut:
    """`dry_run` defaults to true: it counts what would go out and writes nothing. A real send needs `dry_run=false` and
    `X-Reviewer-ID`, and is refused (409, with the blockers) while the readiness check reports any. A channel that is
    not configured is counted as simulated and is never logged as sent."""
    if dry_run:
        return DispatchOut.model_validate(alerts_service.simulate_dispatch(ctx))
    if not ctx.reviewer_id:
        raise ApiError(400, "missing_reviewer", "X-Reviewer-ID is required for a real dispatch.")
    return DispatchOut.model_validate(alerts_service.send_alerts(ctx))
