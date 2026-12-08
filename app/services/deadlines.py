"""Deadline registry: mirrors the persisted records into the tenant's deadlines (replaces `sync_deadlines_to_db` and
the registry button of the Streamlit module)."""
from __future__ import annotations

import logging
from typing import Sequence

from app.reporting.platform_excel_exporter import build_deadlines_from_payload
from app.services.context import ServiceContext
from app.services.errors import StaleGrid
from app.services.extraction import SAVE_ATTEMPTS, build_payload, read_results
from app.services.ingestion import live_documents
from app.storage.errors import NotFound, ResultConflict
from app.storage.protocols import DeadlineWrite

logger = logging.getLogger(__name__)


def _sync_once(ctx: ServiceContext, document_ids: Sequence[str]) -> int:
    docs = live_documents(ctx, document_ids)
    results = read_results(ctx, docs)
    writes = [
        DeadlineWrite(
            deadline_id=d["id"], module_id=d["module_id"], schema_name=d["schema_name"], field_name=d["field_name"],
            description=d["description"], due_date=d["due_date"], thresholds=tuple(d["thresholds"]),
            source_document_id=d["source_document_id"], source_document=d["source_document"],
            source_page=d["source_page"])
        for d in build_deadlines_from_payload(build_payload(results), {d.filename for d in docs})]
    ctx.repos.deadlines.sync_documents(writes, expected=results, tenant_id=ctx.tenant_id)
    return len(writes)


def sync_deadlines(ctx: ServiceContext, document_ids: Sequence[str]) -> int:
    """Upsert the deadlines the records of these documents currently produce and deactivate the stale ones of these
    uploads (by upload id only). An empty workspace deactivates nothing. Returns the number of live deadlines.

    The whole sync is one write against the records it was built from (ADR 0011): when a record changes or a document
    is removed meanwhile, it is rebuilt from a fresh read; `StaleGrid` after `SAVE_ATTEMPTS`. A `DeadlineIdConflict`
    writes nothing.
    """
    for attempt in range(1, SAVE_ATTEMPTS):
        try:
            return _sync_once(ctx, document_ids)
        except (NotFound, ResultConflict):
            logger.warning("deadline_sync_outdated attempt=%d", attempt)
    try:
        return _sync_once(ctx, document_ids)
    except (NotFound, ResultConflict) as exc:
        raise StaleGrid("I record stanno cambiando: ripeti la sincronizzazione delle scadenze.") from exc


def clear_registry(ctx: ServiceContext) -> int:
    """Soft-delete every active deadline of the tenant. The alert log is left intact for audit."""
    return ctx.repos.deadlines.deactivate_all(tenant_id=ctx.tenant_id)
