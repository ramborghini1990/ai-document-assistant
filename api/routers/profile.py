"""Company profile (header and signatures of the official reports). One row per installation, so default-tenant only."""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import ActorCtx, Ctx, DefaultTenantOnly
from api.schemas import ProfileIn, ProfileOut
from app.services import profile as profile_service

router = APIRouter(prefix="/profile", tags=["profile"], dependencies=[DefaultTenantOnly])


@router.get("")
def get_profile(ctx: Ctx) -> ProfileOut:
    return ProfileOut(**profile_service.load_profile())


@router.put("")
def put_profile(body: ProfileIn, ctx: ActorCtx) -> ProfileOut:
    """Values are stored trimmed. Needs `X-Reviewer-ID`."""
    return ProfileOut(**profile_service.save_profile(**body.model_dump()))
