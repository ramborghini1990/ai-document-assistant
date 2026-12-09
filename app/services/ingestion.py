"""Document ingestion and workspace lifecycle (replaces `process_single_document`, `remove_single_document` and
`_reset_vector_index_callback` of the Streamlit module).

A workspace is the list of `document_id`s a session owns. The repositories hold the content; names are display only.
"""
from __future__ import annotations

import logging
import uuid
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from app.domain.models import DocumentRef
from app.rag.chunker import split_text_into_chunks
from app.services.context import ServiceContext
from app.services.embedding_batches import embed_texts
from app.services.errors import AmbiguousDocumentNames, NoDocuments, UnreadableDocument
from app.services.results import IngestResult
from app.storage.errors import NotFound
from app.storage.protocols import StoredDocument

logger = logging.getLogger(__name__)

StepFn = Callable[[float, str], None]
READY = "Ready"


def ingest_document(ctx: ServiceContext, file: object, name: str, on_step: Optional[StepFn] = None) -> IngestResult:
    """Read, chunk, embed and store one uploaded file under a fresh `document_id`.

    `on_step(fraction, label)` reports real progress. Either everything is persisted (row, page text, chunks) or
    nothing is: a failure after the document row exists removes the chunks and marks the row removed again.
    Raises `UnreadableDocument` when the file has no readable text or no valid chunk; other failures (embedding,
    index, storage) propagate unchanged.
    """
    if not isinstance(name, str) or not name.strip():
        raise ValueError("name must be a non-empty file name")
    step = on_step or (lambda fraction, label: None)

    step(0.05, "lettura del documento")
    try:
        raw_pages = ctx.loader.load(file, name)
    except Exception as exc:  # noqa: BLE001 - any loader failure means the file cannot be read
        raise UnreadableDocument(str(exc)) from exc
    if not raw_pages:
        raise UnreadableDocument("Nessun testo leggibile estratto dal documento.")

    step(0.2, "suddivisione in segmenti")
    pages = [{**page, "document_name": name} for page in raw_pages]
    document_id = str(uuid.uuid4())              # identity of this upload; the file name is a display name only
    chunks = split_text_into_chunks(pages, name, document_id=document_id)
    if not chunks:
        raise UnreadableDocument("Il documento non ha prodotto chunk validi.")

    step(0.35, f"{len(chunks)} segmenti - indicizzazione vettoriale in corso")
    embeddings = embed_texts(ctx, [c["text"] for c in chunks], _embedding_progress(step, len(chunks)))
    if len(embeddings) != len(chunks):
        raise RuntimeError("the embedder returned a different number of vectors than chunks")

    ctx.repos.documents.add(ctx.user_id, name, document_id=document_id, tenant_id=ctx.tenant_id)
    try:
        ctx.repos.documents.save_pages(document_id, pages, tenant_id=ctx.tenant_id)
        step(0.85, f"{len(chunks)} segmenti - salvataggio nell'indice")
        ctx.index.add_chunks(chunks, embeddings, tenant_id=ctx.tenant_id)
    except Exception:
        _roll_back(ctx, document_id)
        raise
    return IngestResult(document_id=document_id, name=name, chunks=len(chunks), pages=len(pages))


def _embedding_progress(step: StepFn, count: int) -> Callable[[int, int, Optional[float]], None]:
    """Maps the embedding of `count` chunks onto the 0.35 - 0.85 stretch of the upload. The last batch is not reported
    here: the step that follows (0.85) says it is done, so a document that fits one batch reports what it always did."""

    def report(done: int, total: int, waiting: Optional[float]) -> None:
        fraction = 0.35 + 0.5 * done / total
        if waiting is not None:
            step(fraction, f"{count} segmenti - limite di richieste del servizio, attesa di {waiting:g} s")
        elif done < total:
            step(fraction, f"{count} segmenti - indicizzazione vettoriale {done}/{total}")

    return report


def _roll_back(ctx: ServiceContext, document_id: str) -> None:
    """Best effort and never masks the original error: the next listing simply does not show the document."""
    try:
        ctx.index.remove_document(document_id, tenant_id=ctx.tenant_id)
    except Exception:  # noqa: BLE001
        logger.warning("rollback_index_failed document_id=%s", document_id, exc_info=True)
    try:
        ctx.repos.documents.mark_removed(document_id, tenant_id=ctx.tenant_id)
    except Exception:  # noqa: BLE001
        logger.warning("rollback_document_failed document_id=%s", document_id, exc_info=True)


def remove_document(ctx: ServiceContext, document_id: str) -> None:
    """Remove one upload: deactivate its deadlines, delete its chunks (by id), then soft-delete the row (which also
    drops its page text and extraction records, and deactivates the deadlines again in the same transaction, so a sync
    that ran in between leaves none active, ADR 0011). Review events stay (audit trail). Raises `NotFound` for an
    unknown, already removed or foreign-tenant document, and then touches nothing."""
    if ctx.repos.documents.get(document_id, tenant_id=ctx.tenant_id) is None:
        raise NotFound(f"document {document_id!r} not found")
    ctx.repos.deadlines.deactivate_for_document(document_id, tenant_id=ctx.tenant_id)
    ctx.index.remove_document(document_id, tenant_id=ctx.tenant_id)
    ctx.repos.documents.mark_removed(document_id, tenant_id=ctx.tenant_id)


def reset_workspace(ctx: ServiceContext, document_ids: Sequence[str]) -> int:
    """Remove exactly these uploads (the index is shared with other sessions). Unknown ids are skipped; an empty
    list removes nothing. Returns how many documents were removed."""
    removed = 0
    for document_id in document_ids:
        try:
            remove_document(ctx, document_id)
        except NotFound:
            continue
        removed += 1
    return removed


def list_workspace(ctx: ServiceContext, document_ids: Sequence[str]) -> List[DocumentRef]:
    """The live documents among `document_ids`, in that order. Removed and foreign-tenant ids are skipped."""
    out: List[DocumentRef] = []
    for document_id in document_ids:
        stored = ctx.repos.documents.get(document_id, tenant_id=ctx.tenant_id)
        if stored is None:
            continue
        out.append(DocumentRef(
            document_id=stored.document_id, name=stored.filename,
            chunks=ctx.index.count_chunks(document_id, tenant_id=ctx.tenant_id),
            pages=tuple(ctx.repos.documents.get_pages(document_id, tenant_id=ctx.tenant_id)),
            status=READY,
        ))
    return out


def workspace(ctx: ServiceContext, session_ids: Sequence[str], *, whole_archive: bool) -> List[DocumentRef]:
    """What a UI session works on: the documents it uploaded, or, for a caller that cannot upload and so has none of its
    own, every live document of the tenant (ADR 0013). The adapter says which, from the caller's role."""
    ids = [d.document_id for d in list_tenant_documents(ctx)] if whole_archive else session_ids
    return list_workspace(ctx, ids)


def list_tenant_documents(ctx: ServiceContext) -> List[StoredDocument]:
    """Every live document of the tenant (cheap: no page text, no index call). The only tenant-wide listing: every
    other use-case takes an explicit id list, and an adapter decides how the caller names its documents."""
    return list(ctx.repos.documents.list_documents(tenant_id=ctx.tenant_id))


def live_documents(ctx: ServiceContext, document_ids: Sequence[str]) -> List[StoredDocument]:
    """Stored rows of the live documents among `document_ids` (cheap: no page text, no index call)."""
    found = (ctx.repos.documents.get(i, tenant_id=ctx.tenant_id) for i in document_ids)
    return [d for d in found if d is not None]


def require_live_documents(ctx: ServiceContext, document_ids: Sequence[str]) -> List[StoredDocument]:
    """`live_documents`, but raises `NoDocuments` when none of the ids is a live document of the tenant (a removed or
    foreign id counts as unknown). For callers that must answer "nothing there" instead of an empty result."""
    docs = live_documents(ctx, document_ids)
    if not docs:
        raise NoDocuments("Nessun documento attivo tra quelli indicati.")
    return docs


def _unique_names(pairs: Sequence[Tuple[str, str]]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for name, document_id in pairs:
        if name in out:
            raise AmbiguousDocumentNames(f"Più documenti con lo stesso nome: {name}")
        out[name] = document_id
    return out


def ids_by_name(docs: Sequence[DocumentRef]) -> Dict[str, str]:
    """display name -> document id. Raises `AmbiguousDocumentNames` when two documents share a name, because the
    legacy pipeline structures are keyed by name."""
    return _unique_names([(d.name, d.document_id) for d in docs])


def stored_ids_by_name(docs: Sequence[StoredDocument]) -> Dict[str, str]:
    """Same as `ids_by_name` for stored rows."""
    return _unique_names([(d.filename, d.document_id) for d in docs])
