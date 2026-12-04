"""Company profile of the tenant (header and signatures of the official reports)."""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import ActorCtx, Ctx, allow
from api.schemas import ProfileIn, ProfileOut
from app.services.auth import Permission
from app.services import profile as profile_service

router = APIRouter(prefix="/profile", tags=["profile"])


@router.get("", dependencies=[allow(Permission.READ)])
def get_profile(ctx: Ctx) -> ProfileOut:
    return ProfileOut(**profile_service.load_profile(ctx))


@router.put("", dependencies=[allow(Permission.PROFILE_WRITE)])
def put_profile(body: ProfileIn, ctx: ActorCtx) -> ProfileOut:
    """Values are stored trimmed. Needs a reviewer."""
    return ProfileOut(**profile_service.save_profile(ctx, **body.model_dump()))
