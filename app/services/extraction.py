"""Structured extraction use-cases (replaces the manual extraction block and the pipeline run of the Streamlit module).

Results are persisted per (document, schema) through `repos.extractions`, so the repository is the single source of
truth: `load_payload` rebuilds the aggregated `{module: {schema: result}}` view the exporters and the chat consume.
A result is replaced by compare-and-set together with the audit of the edits it discards (`replace_results`,
ADR 0011): other processes write the same documents.
Worker threads run only the injected `extract_fn` (checked per record); every repository write is done afterwards on
the calling thread. The same goes for the model quota (ADR 0021): one `extraction` unit per (document, schema), taken on
the calling thread before the batch starts and given back for each task that failed.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.domain.quota import QuotaKind
from app.extraction.pipeline import pending_tasks, run_batch_extraction
from app.extraction.registry import resolve_schema
from app.services import quota
from app.services.context import ServiceContext
from app.services.errors import ExtractionFailed, NoDocuments, ReviewRejected
from app.services.ingestion import live_documents, stored_ids_by_name
from app.services.ports import ExtractFn
from app.services.results import ExtractionOutcome, Route
from app.storage.errors import NotFound, ResultConflict
from app.storage.protocols import ResultWrite, ReviewEdit, StoredDocument

logger = logging.getLogger(__name__)

TaskProgress = Callable[[int, int, str, str, Optional[str]], None]       # done, total, document, schema, error
DocProgress = Callable[[int, int, str, Optional[str]], None]             # done, total, document, error
Payload = Dict[str, Dict[str, Dict[str, Any]]]
Snapshot = Dict[str, Dict[str, ExtractionResult]]                         # document id -> schema -> stored result

REEXTRACTED = "reextracted"
ROUTE_CHANGED = "route_changed"
SAVE_ATTEMPTS = 3
REMOVED_MEANWHILE = "Documento rimosso durante l'analisi: il risultato non è stato salvato."
CHANGED_MEANWHILE = ("I record sono cambiati più volte durante il salvataggio: il risultato non è stato salvato. "
                     "Ripeti l'analisi del documento.")
_ABSENT = FieldValue(raw_value=None, normalized_value=None, status=FieldStatus.MISSING)


# ----------------------------------------------------------------------------- reading
def read_results(ctx: ServiceContext, docs: Sequence[StoredDocument]) -> Snapshot:
    """Every stored result of these documents, emptied ones included, as they are now. A caller that writes back passes
    what it read here as `expected`, so a change made in between is refused (ADR 0011)."""
    out: Snapshot = {}
    for doc in docs:
        found = out.setdefault(doc.document_id, {})
        for schema in ctx.repos.extractions.list_schemas(doc.document_id, tenant_id=ctx.tenant_id):
            result = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
            if result is not None:
                found[schema] = result
    return out


def build_payload(results: Snapshot) -> Payload:
    """`{module_id: {schema: result}}` of a snapshot. Same shape as the old `collect_payload` output: records sorted
    by (document, page), `errors` and `processed_documents` merged."""
    grouped: Dict[Route, Dict[str, Any]] = {}
    for document_id, by_schema in results.items():
        for schema, result in by_schema.items():
            if not (result.records or result.errors or result.processed_documents):
                continue                                                  # an evicted (emptied) result
            if result.module_id is None:
                raise ValueError(f"stored result {document_id}/{schema} has no module_id")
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


def load_payload(ctx: ServiceContext, document_ids: Sequence[str]) -> Payload:
    """`build_payload` of what the repository holds now for these documents (removed and foreign ids are skipped)."""
    return build_payload(read_results(ctx, live_documents(ctx, document_ids)))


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


def _has_edited_value(record: Record) -> bool:
    """True when a reviewer edited any field of the record or of one of its child records (ADR 0016)."""
    return (any(v.status is FieldStatus.EDITED for v in record.fields.values())
            or any(v.status is FieldStatus.EDITED for kids in record.children.values() for k in kids
                   for v in k.fields.values()))


def _require_reviewer_for_edits(ctx: ServiceContext, targets: Sequence[Tuple[StoredDocument, str]]) -> None:
    """Refuse the whole request, before any model call or replacement, when a blank reviewer would have to discard
    EDITED values: the audit of those values needs a reviewer (checked once per request, never per document)."""
    if ctx.reviewer_id.strip():
        return
    for doc, schema in targets:
        stored = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
        if stored is not None and any(_has_edited_value(r) for r in stored.records):
            raise ReviewRejected("Impossibile sostituire valori revisionati: revisore non identificato.")


def _discarded_edits(old: Optional[ExtractionResult], route: Route, new_records: Sequence[Record],
                     reason: str) -> List[ReviewEdit]:
    """One review entry per EDITED value of the stored result `old` that a replacement throws away. The new value is the
    same field of the record with the same `record_key` in `new_records`, or MISSING when there is none (a failed
    extraction, an evicted route, a hand-added row)."""
    module_id, schema = route
    if old is None:
        return []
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
        # the edited values of the child records are discarded with their record: same rule, matched by `child_key`
        new_sets = replacement.children if replacement is not None else {}
        for set_name, kids in record.children.items():
            new_kids = {k.child_key: k for k in new_sets.get(set_name, ())}
            for kid in kids:
                new_kid = new_kids.get(kid.child_key)
                for name, value in kid.fields.items():
                    if value.status is not FieldStatus.EDITED:
                        continue
                    new_value = new_kid.fields.get(name) if new_kid is not None else None
                    edits.append(ReviewEdit(
                        schema_name=schema, field_name=f"{set_name}[{kid.child_key}].{name}",
                        new_value=new_value or _ABSENT, old_value=value, module_id=module_id,
                        record_key=record.record_key, source_page=kid.source_page, reason=reason))
    return edits


def _replace_once(ctx: ServiceContext, doc: StoredDocument, route: Route, result: ExtractionResult,
                  reason: str) -> None:
    old = ctx.repos.extractions.load_result(doc.document_id, route[1], tenant_id=ctx.tenant_id)
    edits = _discarded_edits(old, route, result.records, reason)
    if edits and not ctx.reviewer_id.strip():
        raise ReviewRejected("Impossibile sostituire valori revisionati: revisore non identificato.")
    ctx.repos.extractions.replace_results([ResultWrite(doc.document_id, result, old, tuple(edits))],
                                          reviewer_id=ctx.reviewer_id, tenant_id=ctx.tenant_id)


def _replace(ctx: ServiceContext, doc: StoredDocument, route: Route, result: ExtractionResult, reason: str) -> None:
    """Replace the stored result of (document, schema), auditing the EDITED values it discards, in one write. When the
    stored result changed after it was read (a review saved meanwhile), it is read again, so those edits are audited
    too; the extraction itself is never repeated. `ResultConflict` after `SAVE_ATTEMPTS`, `NotFound` for a document
    removed meanwhile."""
    for attempt in range(1, SAVE_ATTEMPTS):
        try:
            _replace_once(ctx, doc, route, result, reason)
            return
        except ResultConflict:
            logger.warning("result_changed_during_save document_id=%s schema=%s attempt=%d",
                           doc.document_id, route[1], attempt)
    _replace_once(ctx, doc, route, result, reason)


def _persist_batch(ctx: ServiceContext, results: Mapping[Route, Dict[str, Any]],
                   docs_by_name: Mapping[str, StoredDocument]) -> Tuple[int, Dict[str, str], List[Route], List[Tuple[str, Route]]]:
    """Save every processed or failed document of the batch under its own id. A failed document replaces its previous
    result for that schema with the error (as the old `merge_result` did). A document that cannot be saved (removed
    meanwhile, changing too often, or holding new edits that a blank reviewer may not discard) is reported in the errors
    and the others are still saved. Returns (records saved,
    errors by name, changed routes, (document id, route) of the documents extracted)."""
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
            try:
                _replace(ctx, doc, route, result, REEXTRACTED)
            except NotFound:
                errors.setdefault(name, REMOVED_MEANWHILE)
                continue
            except ResultConflict:
                errors.setdefault(name, CHANGED_MEANWHILE)
                continue
            except ReviewRejected as exc:        # a blank reviewer met edits saved after the check of the request
                errors.setdefault(name, str(exc))
                continue
            if error is None:
                total += len(result.records)
                done.append((doc.document_id, route))
            if route not in changed:
                changed.append(route)
    return total, errors, changed, done


def _evict(ctx: ServiceContext, doc: StoredDocument, route: Route) -> bool:
    """Empty the stored result of (document, schema). The repository has no per-schema delete, so an empty result is
    saved; `load_payload` ignores empty results. Returns True when something was stored there. `ExtractionFailed`
    when the result keeps changing (nothing was evicted for this document, and no model was called yet)."""
    module_id, schema = route
    existing = ctx.repos.extractions.load_result(doc.document_id, schema, tenant_id=ctx.tenant_id)
    if existing is None or not (existing.records or existing.errors or existing.processed_documents):
        return False
    try:
        _replace(ctx, doc, route, ExtractionResult(schema=schema, module_id=module_id), ROUTE_CHANGED)
    except NotFound:
        return False                                                   # removed meanwhile: nothing left to evict
    except ResultConflict as exc:
        raise ExtractionFailed(f"I record di {doc.filename} stanno cambiando: ripeti l'analisi.") from exc
    return True


def _metered_batch(ctx: ServiceContext, tasks: Sequence[Any],
                   run: Callable[[], Mapping[Route, Dict[str, Any]]]) -> Mapping[Route, Dict[str, Any]]:
    """Run a batch of `tasks` (one model operation each) against the tenant's quota (ADR 0021). The units are taken here, on
    the calling thread, before the first model call: a batch that does not fit raises `QuotaExceeded` and runs nothing. A
    task that failed is given back, and so is the whole batch when `run` raises; a result that is delivered stays counted
    even if saving it fails afterwards, because the model did the work."""
    reservation = quota.reserve(ctx, QuotaKind.EXTRACTION, len(tasks))
    try:
        results = run()
    except BaseException:
        quota.refund(ctx, reservation)
        raise
    quota.refund(ctx, reservation, sum(len(res.get("errors") or {}) for res in results.values()))
    return results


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

    results = _metered_batch(ctx, tasks, lambda: run_batch_extraction(
        tasks, _pages(ctx, docs), max_workers=1, on_progress=progress, extract_fn=_checked(ctx.extract_fn), doc_ids=ids))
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
        results = _metered_batch(ctx, tasks, lambda: run_batch_extraction(
            tasks, _pages(ctx, docs), max_workers=3, on_progress=on_task, extract_fn=_checked(ctx.extract_fn),
            doc_ids=ids))
        total, errors, saved_routes, done = _persist_batch(ctx, results, by_name)
        for route in saved_routes:
            if route not in changed:
                changed.append(route)
        for document_id, route in done:
            new_routed[document_id] = route
    return ExtractionOutcome(n_tasks=len(tasks), total_records=total, errors=errors,
                             changed_routes=tuple(changed), routed_to=new_routed)
