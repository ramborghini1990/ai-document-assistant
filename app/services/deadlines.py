"""Deadline registry: mirrors the persisted records into the tenant's deadlines (replaces `sync_deadlines_to_db` and
the registry button of the Streamlit module)."""
from __future__ import annotations

from typing import Sequence

from app.reporting.platform_excel_exporter import build_deadlines_from_payload
from app.services.context import ServiceContext
from app.services.extraction import load_payload
from app.services.ingestion import live_documents


def sync_deadlines(ctx: ServiceContext, document_ids: Sequence[str]) -> int:
    """Upsert the deadlines the records of these documents currently produce and deactivate the stale ones of these
    uploads (by upload id only). An empty workspace deactivates nothing. Returns the number of live deadlines.

    Every write goes through `repos.deadlines`, so rows are stamped with the tenant. Each upsert is its own
    transaction: a `DeadlineIdConflict` stops the sync and earlier upserts stay.
    """
    docs = live_documents(ctx, document_ids)
    ids = [d.document_id for d in docs]
    payload = load_payload(ctx, ids)
    deadlines = build_deadlines_from_payload(payload, {d.filename for d in docs})
    for d in deadlines:
        ctx.repos.deadlines.upsert(
            d["id"], d["module_id"], d["schema_name"], d["field_name"], d["description"], d["due_date"],
            d["thresholds"], source_document=d["source_document"], source_page=d["source_page"],
            source_document_id=d.get("source_document_id"), tenant_id=ctx.tenant_id)
    ctx.repos.deadlines.deactivate_missing({d["id"] for d in deadlines}, ids, tenant_id=ctx.tenant_id)
    return len(deadlines)


def clear_registry(ctx: ServiceContext) -> int:
    """Soft-delete every active deadline of the tenant. The alert log is left intact for audit."""
    return ctx.repos.deadlines.deactivate_all(tenant_id=ctx.tenant_id)
