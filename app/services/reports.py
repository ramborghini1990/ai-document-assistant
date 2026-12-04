"""Report building (replaces `_build_platform_report`, `_build_platform_word` and the export block of the Streamlit
module). Reports are built from the persisted records of the workspace; the Excel and Word of one request share one
snapshot and one timestamp."""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

from app.extraction.pipeline import collect_errors
from app.reporting.excel_exporter import create_styled_excel_report
from app.reporting.platform_excel_exporter import create_platform_excel_report
from app.reporting.word_exporter import create_styled_word_report
from app.services.catalog import module
from app.services.context import ServiceContext
from app.services.extraction import Payload, load_payload
from app.services.ingestion import live_documents
from app.services.profile import load_profile
from app.services.results import ModuleExports, ReportBundle, Route
from app.services.routing import list_route_options

SelectedFields = Mapping[str, Mapping[str, Sequence[str]]]       # module -> schema -> field names


def _has_records(payload: Payload, module_id: str) -> bool:
    return any(res.get("records") for res in payload.get(module_id, {}).values())


def _prefix(module_id: str) -> str:
    return str(module(module_id).report.get("filename_prefix", "REPORT"))


def _selected(selected: SelectedFields, module_id: str) -> Dict[str, List[str]]:
    return {schema: list(fields) for schema, fields in selected.get(module_id, {}).items()}


def build_module_exports(ctx: ServiceContext, document_ids: Sequence[str], module_id: str,
                         selected_fields: Mapping[str, Sequence[str]]) -> ModuleExports:
    """Official Excel and Word of one module (`selected_fields`: schema -> field names to include; empty = all)."""
    docs = live_documents(ctx, document_ids)
    schemas = load_payload(ctx, [d.document_id for d in docs]).get(module_id, {})
    names = [d.filename for d in docs]
    profile = load_profile(ctx)
    chosen = {schema: list(fields) for schema, fields in selected_fields.items()}
    return ModuleExports(
        xlsx=create_styled_excel_report(extracted_data_by_schema=schemas, source_documents=names,
                                        company_profile=profile, selected_fields_by_schema=chosen,
                                        module_id=module_id),
        docx=create_styled_word_report(extracted_data_by_schema=schemas, source_documents=names,
                                       company_profile=profile, selected_fields_by_schema=chosen,
                                       module_id=module_id),
        prefix=_prefix(module_id),
    )


def build_platform_report(ctx: ServiceContext, document_ids: Sequence[str], routes: Mapping[str, Optional[Route]],
                          preferred_module: str, selected_fields: SelectedFields) -> ReportBundle:
    """The 4-sheet platform Excel and the Word audit report of the module that actually holds records (the preferred
    module first). `routes` maps document id -> route and only labels the routing sheet."""
    docs = live_documents(ctx, document_ids)
    by_id = {d.document_id: d.filename for d in docs}
    payload = load_payload(ctx, list(by_id))
    labels = {o.route: o.label for o in list_route_options()}
    routing = {by_id[i]: labels[r] for i, r in routes.items() if r is not None and i in by_id and r in labels}
    profile: Dict[str, Any] = dict(load_profile(ctx))

    xlsx = create_platform_excel_report(
        documents=[{"filename": name} for name in by_id.values()], extracted_data_all_modules=payload,
        company_profile=profile, routing=routing, errors=collect_errors(payload))

    target = preferred_module
    if not _has_records(payload, target):
        target = next((m for m in payload if _has_records(payload, m)), preferred_module)
    docx = create_styled_word_report(
        extracted_data_by_schema=payload.get(target, {}), source_documents=list(by_id.values()),
        company_profile=profile, selected_fields_by_schema=_selected(selected_fields, target), module_id=target)
    return ReportBundle(xlsx=xlsx, docx=docx, docx_prefix=_prefix(target), generated_at=ctx.now())
