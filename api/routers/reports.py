"""Excel and Word exports, built from the tenant's stored records and company profile."""
from __future__ import annotations

import re
from typing import Dict, Mapping, Optional, Tuple

from fastapi import APIRouter, Response

from api.deps import Ctx, allow
from api.schemas import ModuleReportIn, PlatformReportIn, ReportFormat
from app.services.auth import Permission
from app.services import catalog, ingestion
from app.services import reports as reports_service

router = APIRouter(prefix="/reports", tags=["reports"])

MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}


def _file(content: bytes, prefix: str, stamp: str, fmt: ReportFormat) -> Response:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", prefix).strip("_") or "REPORT"
    return Response(content=content, media_type=MEDIA_TYPES[fmt],
                    headers={"Content-Disposition": f'attachment; filename="{safe}_{stamp}.{fmt}"'})


@router.post("/module/{module_id}", dependencies=[allow(Permission.REPORTS_EXPORT)])
def module_report(module_id: str, body: ModuleReportIn, ctx: Ctx, format: ReportFormat = "xlsx") -> Response:
    """The official Excel or Word report of one module, built from the stored records of the given documents."""
    catalog.require_module(module_id)
    ingestion.require_live_documents(ctx, body.document_ids)
    exports = reports_service.build_module_exports(ctx, body.document_ids, module_id, body.selected_fields)
    return _file(exports.xlsx if format == "xlsx" else exports.docx, exports.prefix,
                 f"{ctx.now():%Y%m%d_%H%M%S}", format)


@router.post("/platform", dependencies=[allow(Permission.REPORTS_EXPORT)])
def platform_report(body: PlatformReportIn, ctx: Ctx, format: ReportFormat = "xlsx") -> Response:
    """The 4-sheet platform Excel or the Word audit report. Excel and Word of one request share one snapshot."""
    catalog.require_module(body.preferred_module)
    ingestion.require_live_documents(ctx, body.document_ids)
    routes: Dict[str, Optional[Tuple[str, str]]] = {
        document_id: None if route is None else route.as_tuple() for document_id, route in body.routes.items()}
    selected: Mapping[str, Mapping[str, list[str]]] = body.selected_fields
    bundle = reports_service.build_platform_report(ctx, body.document_ids, routes, body.preferred_module, selected)
    return _file(bundle.xlsx if format == "xlsx" else bundle.docx, "PLATFORM" if format == "xlsx" else bundle.docx_prefix,
                 f"{bundle.generated_at:%Y%m%d_%H%M%S}", format)
