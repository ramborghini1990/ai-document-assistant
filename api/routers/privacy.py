"""Personal data export and erasure of one subject of the caller's tenant (ADR 0020). Admin only
(`Permission.PRIVACY_MANAGE`). POST for both, with the subject in the body: an email address in a URL would end up in
access logs. An erasure answers with a receipt that names what it left on purpose."""
from __future__ import annotations

from fastapi import APIRouter

from api.deps import ActorCtx, allow
from api.schemas import ErasureReceiptOut, PersonalDataExportOut, PrivacyErasureIn, PrivacyExportIn
from app.services import privacy as privacy_service
from app.services.auth import Permission

router = APIRouter(prefix="/privacy", tags=["privacy"])


@router.post("/export", dependencies=[allow(Permission.PRIVACY_MANAGE)])
def export_subject(body: PrivacyExportIn, ctx: ActorCtx) -> PersonalDataExportOut:
    """Everything the tenant stores about a user or a recipient, or where a text occurs in the given documents (places
    only, never the text). Changes nothing."""
    return PersonalDataExportOut.model_validate(privacy_service.export_subject(
        ctx, body.kind, body.subject, channel=body.channel, document_ids=body.document_ids))


@router.post("/erasure", dependencies=[allow(Permission.PRIVACY_MANAGE)])
def erase_subject(body: PrivacyErasureIn, ctx: ActorCtx) -> ErasureReceiptOut:
    """Pseudonymize or delete what is mutable about a user or a recipient, and append the ledger entry. The audit trail
    stays, as the receipt says."""
    return ErasureReceiptOut.model_validate(privacy_service.erase_subject(
        ctx, body.kind, body.subject, channel=body.channel))
