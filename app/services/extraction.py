"""Structured extraction use-cases (replaces the manual extraction block and the pipeline run of the Streamlit module).

Results are persisted per (document, schema) through `repos.extractions`, so the repository is the single source of
truth: `load_payload` rebuilds the aggregated `{module: {schema: result}}` view the exporters and the chat consume.
Worker threads run only the injected `extract_fn` (checked per record); every repository write is done afterwards on
the calling thread.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.extraction.pipeline import pending_tasks, run_batch_extraction
from app.extraction.registry import resolve_schema
from app.services.context import ServiceContext
from app.services.errors import ExtractionFailed, NoDocuments, ReviewRejected
from app.services.ingestion import live_documents, stored_ids_by_name
from app.services.ports import ExtractFn
from app.services.results import ExtractionOutcome, Route
from app.storage.protocols import ReviewEdit, StoredDocument

logger = logging.getLogger(__name__)

TaskProgress = Callable[[int, int, str, str, Optional[str]], None]       # done, total, document, schema, error
DocProgress = Callable[[int, int, str, Optional[str]], None]             # done, total, document, error
Payload = Dict[str, Dict[str, Dict[str, Any]]]

REEXTRACTED = "reextracted"
ROUTE_CHANGED = "route_changed"
_ABSENT = FieldValue(raw_value=None, normalized_value=None, status=FieldStatus.MISSING)


# ----------------------------------------------------------------------------- reading
def load_payload(ctx: ServiceContext, document_ids: Sequence[str]) -> Payload:
    """`{module_id: {schema: result}}` for these documents, rebuilt from the repository. Same shape as the old
    `collect_payload` output: records sorted by (document, page), `errors` and `processed_documents` merged."""
    grouped: Dict[Route, Dict[str, Any]] = {}
    for doc in live_documents(ctx, document_ids):
        for schema in ctx.repos.extractions.list_schemas(doc.document_id, tenant_id=ctx.tenant_id):
            result = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
            if result is None or not (result.records or result.errors or result.processed_documents):
                continue                                                  # an evicted (emptied) result
            if result.module_id is None:
                raise ValueError(f"stored result {doc.document_id}/{schema} has no module_id")
            entry = grouped.setdefault((result.module_id, schema), {
                "schema": schema, "module_id": result.module_id, "records": [], "errors": {},
                "processed_documents": []})
            entry["records"].extend(r.to_dict() for r in result.records)
            entry["errors"].update(result.errors or {})
            entry["processed_documents"].extend(result.processed_documents or ())
    payload: Payload = {}
    for (module_id, schema), entry in grouped.items():
        entry["records"].sort(key=lambda r: (r.get("source_document") or "", r.get("source_page") or 0))
        entry["total_records"] = len(entry["records"])
        entry["processed_documents"] = sorted(set(entry["processed_documents"]))
        payload.setdefault(module_id, {})[schema] = entry
    return payload


def load_records(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str) -> List[Dict[str, Any]]:
    """The current records of one schema (extraction plus any saved review), in the order the review grid shows."""
    return list(load_payload(ctx, document_ids).get(module_id, {}).get(schema_name, {}).get("records", []))


# ----------------------------------------------------------------------------- writing
def _checked(fn: ExtractFn) -> Callable[..., Dict[str, Any]]:
    """Wrap the extractor so that a record that is not exactly one of this upload's valid records fails the
    document (recorded as its error) instead of being stored: the upload id is never stamped or guessed."""

    def run(pages: List[Dict[str, Any]], schema_name: str, *, module_id: Optional[str] = None,
            source_document: str = "", source_document_id: Optional[str] = None) -> Dict[str, Any]:
        out = fn(pages, schema_name, module_id=module_id, source_document=source_document,
                 source_document_id=source_document_id)
        for index, record in enumerate(out.get("records") or []):
            if record.get("source_document_id") != source_document_id or record.get("source_document") != source_document:
                raise ValueError(f"record {index}: source_document_id missing or different from the upload id")
            try:
                Record.from_dict(record)
            except ValueError as exc:
                raise ValueError(f"record {index}: {exc}") from None
        return out

    return run


def _require_route(module_id: str, schema_name: str) -> None:
    try:
        resolve_schema(schema_name, module_id)
    except (ValueError, KeyError) as exc:
        raise ExtractionFailed(f"Schema non valido: {module_id}::{schema_name}") from exc


def require_route(module_id: str, schema_name: str) -> None:
    """Raises `ExtractionFailed` unless (module, schema) is in the registry. Lets a caller (the job submission) refuse a
    bad route before it queues anything; `run_*_extraction` still checks it again."""
    _require_route(module_id, schema_name)


def _require_reviewer_for_edits(ctx: ServiceContext, targets: Sequence[Tuple[StoredDocument, str]]) -> None:
    """Refuse the whole request, before any model call or replacement, when a blank reviewer would have to discard
    EDITED values: the audit of those values needs a reviewer (checked once per request, never per document)."""
    if ctx.reviewer_id.strip():
        return
    for doc, schema in targets:
        stored = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
        if stored is not None and any(v.status is FieldStatus.EDITED for r in stored.records for v in r.fields.values()):
            raise ReviewRejected("Impossibile sostituire valori revisionati: revisore non identificato.")


def _audit_discarded_edits(ctx: ServiceContext, doc: StoredDocument, route: Route,
                           new_records: Sequence[Record], reason: str) -> None:
    """Append one review event per EDITED value of the stored result that is about to be replaced. The new value is the
    same field of the record with the same `record_key` in `new_records`, or MISSING when there is none (a failed
    extraction, an evicted route, a hand-added row). Written before the replacement, so a crash can over-report."""
    module_id, schema = route
    old = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
    if old is None:
        return
    by_key = {r.record_key: r for r in new_records if r.record_key}
    edits: List[ReviewEdit] = []
    for record in old.records:
        replacement = by_key.get(record.record_key) if record.record_key else None
        for name, value in record.fields.items():
            if value.status is not FieldStatus.EDITED:
                continue
            new_value = replacement.fields.get(name) if replacement is not None else None
            edits.append(ReviewEdit(schema_name=schema, field_name=name, new_value=new_value or _ABSENT,
                                    old_value=value, module_id=module_id, record_key=record.record_key,
                                    source_page=record.source_page, reason=reason))
    if not edits:
        return
    if not ctx.reviewer_id.strip():
        raise ReviewRejected("Impossibile sostituire valori revisionati: revisore non identificato.")
    ctx.repos.reviews.record_edits(doc.document_id, edits, reviewer_id=ctx.reviewer_id, tenant_id=ctx.tenant_id)


def _persist_batch(ctx: ServiceContext, results: Mapping[Route, Dict[str, Any]],
                   docs_by_name: Mapping[str, StoredDocument]) -> Tuple[int, Dict[str, str], List[Route], List[Tuple[str, Route]]]:
    """Save every processed or failed document of the batch under its own id. A failed document replaces its previous
    result for that schema with the error (as the old `merge_result` did). Returns (records saved, errors by name,
    changed routes, (document id, route) of the documents extracted)."""
    total = 0
    errors: Dict[str, str] = {}
    changed: List[Route] = []
    done: List[Tuple[str, Route]] = []
    for route, res in results.items():
        module_id, schema = route
        names = list(dict.fromkeys(list(res.get("processed_documents") or []) + list(res.get("errors") or {})))
        for name in names:
            doc = docs_by_name[name]
            error = (res.get("errors") or {}).get(name)
            if error is not None:
                result = ExtractionResult(schema=schema, module_id=module_id, records=(), errors={name: error})
                errors[name] = error
            else:
                records = tuple(Record.from_dict(r) for r in res["records"]
                                if r.get("source_document_id") == doc.document_id)
                result = ExtractionResult(schema=schema, module_id=module_id, records=records,
                                          processed_documents=(name,))
                total += len(records)
                done.append((doc.document_id, route))
            _audit_discarded_edits(ctx, doc, route, result.records, REEXTRACTED)
            ctx.repos.extractions.save_result(doc.document_id, result, tenant_id=ctx.tenant_id)
        if names and route not in changed:
            changed.append(route)
    return total, errors, changed, done


def _evict(ctx: ServiceContext, doc: StoredDocument, route: Route) -> bool:
    """Empty the stored result of (document, schema). The repository has no per-schema delete, so an empty result is
    saved; `load_payload` ignores empty results. Returns True when something was stored there."""
    module_id, schema = route
    existing = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
    if existing is None or not (existing.records or existing.errors or existing.processed_documents):
        return False
    _audit_discarded_edits(ctx, doc, route, (), ROUTE_CHANGED)
    ctx.repos.extractions.save_result(doc.document_id, ExtractionResult(schema=schema, module_id=module_id),
                                      tenant_id=ctx.tenant_id)
    return True


def _pages(ctx: ServiceContext, docs: Sequence[StoredDocument]) -> Dict[str, List[Dict[str, Any]]]:
    return {d.filename: [dict(p) for p in ctx.repos.documents.get_pages(d.document_id, tenant_id=ctx.tenant_id)]
            for d in docs}


# ----------------------------------------------------------------------------- use-cases
def run_manual_extraction(ctx: ServiceContext, document_ids: Sequence[str], module_id: str, schema_name: str,
                          on_progress: Optional[DocProgress] = None) -> ExtractionOutcome:
    """Extract one schema from the chosen documents, one at a time, and persist the result per document.

    A document already extracted for this schema is replaced; the others are untouched, together with their saved
    reviews. A failing document never stops the batch. Raises `NoDocuments` when none of the ids is a live document
    of the tenant and `ExtractionFailed` for an unknown module or schema (before any model call).
    """
    _require_route(module_id, schema_name)
    docs = live_documents(ctx, document_ids)
    if not docs:
        raise NoDocuments("Nessun documento attivo da analizzare.")
    ids = stored_ids_by_name(docs)
    by_name = {d.filename: d for d in docs}
    tasks = [(name, module_id, schema_name) for name in by_name]
    _require_reviewer_for_edits(ctx, [(d, schema_name) for d in docs])

    def progress(done: int, total: int, doc: str, _schema: str, err: Optional[str]) -> None:
        if on_progress:
            on_progress(done, total, doc, err)

    results = run_batch_extraction(tasks, _pages(ctx, docs), max_workers=1, on_progress=progress,
                                   extract_fn=_checked(ctx.extract_fn), doc_ids=ids)
    total, errors, changed, _done = _persist_batch(ctx, results, by_name)
    return ExtractionOutcome(n_tasks=len(tasks), total_records=total, errors=errors,
                             changed_routes=tuple(changed), routed_to={})


def run_pipeline_extraction(ctx: ServiceContext, document_ids: Sequence[str],
                            routes: Mapping[str, Optional[Route]], routed_to: Mapping[str, Route],
                            on_task: Optional[TaskProgress] = None) -> ExtractionOutcome:
    """Extract the documents that have no result yet for their route (`routes`: document id -> route or None).

    A document whose route changed (or was excluded) since `routed_to` loses its results under the old route first.
    `routed_to` (document id -> route of the last pipeline run) is session bookkeeping owned by the caller; the new
    map comes back in the outcome. Raises `ExtractionFailed` for a route that names a document outside the workspace.
    """
    docs = live_documents(ctx, document_ids)
    by_id = {d.document_id: d for d in docs}
    unknown = sorted(i for i in routes if i not in by_id)
    if unknown:
        raise ExtractionFailed(f"Documento non presente nel workspace: {', '.join(unknown)}")
    for route in routes.values():
        if route is not None:
            _require_route(*route)
    ids = stored_ids_by_name(docs)
    by_name = {d.filename: d for d in docs}

    new_routed: Dict[str, Route] = dict(routed_to)
    changed: List[Route] = []
    _require_reviewer_for_edits(ctx, [(by_id[i], r[1]) for i, r in routes.items() if r is not None]
                                + [(by_id[i], routed_to[i][1]) for i in routes if i in routed_to])
    for document_id, route in routes.items():
        old = routed_to.get(document_id)
        if old and old != route:
            if _evict(ctx, by_id[document_id], old) and old not in changed:
                changed.append(old)
            new_routed.pop(document_id, None)

    effective = {by_id[i].filename: r for i, r in routes.items()}
    tasks = pending_tasks(effective, load_payload(ctx, [d.document_id for d in docs]))
    errors: Dict[str, str] = {}
    total = 0
    if tasks:
        results = run_batch_extraction(tasks, _pages(ctx, docs), max_workers=3, on_progress=on_task,
                                       extract_fn=_checked(ctx.extract_fn), doc_ids=ids)
        total, errors, saved_routes, done = _persist_batch(ctx, results, by_name)
        for route in saved_routes:
            if route not in changed:
                changed.append(route)
        for document_id, route in done:
            new_routed[document_id] = route
    return ExtractionOutcome(n_tasks=len(tasks), total_records=total, errors=errors,
                             changed_routes=tuple(changed), routed_to=new_routed)
