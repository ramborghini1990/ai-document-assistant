import logging
from typing import List, Dict, Any, Optional, Tuple
from app.config import RETRIEVAL_MODES, get_rag_retrieval_settings
from app.rag.embeddings import get_batch_embeddings
from app.rag.hybrid import SCAN_PAGE_SIZE, Key, LexicalScorer, candidate_pool, cosine_distance, fuse
from app.rag.vectorstore import get_chroma_collection

logger = logging.getLogger(__name__)


def _chunk_item(doc_text: str, meta: Any, dist: Optional[float]) -> Dict[str, Any]:
    """The result shape of a retrieved chunk (the prompt builder and the chunk merge read it)."""
    safe_meta = meta if isinstance(meta, dict) else {}
    item = {
        "text": doc_text,
        "metadata": safe_meta,
        "page_number": safe_meta.get("page_number", "N/A"),
        "document_name": safe_meta.get("document_name", "unknown"),
        "distance": dist
    }
    if safe_meta.get("document_id"):      # not invented for legacy chunks
        item["document_id"] = safe_meta["document_id"]
    if isinstance(safe_meta.get("chunk_index"), int):      # likewise: absent on chunks stored before ADR 0015
        item["chunk_index"] = safe_meta["chunk_index"]
    return item


def _key(chroma_id: Any, meta: Any) -> Key:
    """Identity of a chunk across the dense and the lexical list (ADR 0017): `(document_id, chunk_index)`, or, for a
    legacy chunk that lacks either, `(its Chroma id, -1)`. Nothing is guessed from the name or the text."""
    safe_meta = meta if isinstance(meta, dict) else {}
    document_id, position = safe_meta.get("document_id"), safe_meta.get("chunk_index")
    if isinstance(document_id, str) and document_id and isinstance(position, int) and not isinstance(position, bool) \
            and position >= 0:
        return (document_id, position)
    return (str(chroma_id), -1)


def _lexical_scan(collection: Any, query: str, where_filter: Optional[Dict[str, Any]]) -> Tuple[LexicalScorer, Dict[Key, str]]:
    """Stream the text of every chunk in scope through the lexical scorer, a page at a time. Returns the scorer and the
    Chroma id of each chunk (to fetch the winners). Any failure raises: a search that silently lost its lexical half
    would look complete."""
    scorer = LexicalScorer(query)
    ids_by_key: Dict[Key, str] = {}
    offset = 0
    while True:
        page = collection.get(where=where_filter, include=["documents", "metadatas"], limit=SCAN_PAGE_SIZE, offset=offset)
        ids = page.get("ids") or []
        if not ids:
            break
        documents = page.get("documents") or []
        metadatas = page.get("metadatas") or []
        for position, chroma_id in enumerate(ids):
            meta = metadatas[position] if position < len(metadatas) else None
            key = _key(chroma_id, meta)
            ids_by_key[key] = chroma_id
            scorer.add(key, (documents[position] if position < len(documents) else "") or "")
        offset += len(ids)
        if len(ids) < SCAN_PAGE_SIZE:
            break
    return scorer, ids_by_key


def _fetch_with_distance(collection: Any, wanted: Dict[Key, str], query_embedding: List[float]) -> Dict[Key, Dict[str, Any]]:
    """The chunks only the lexical side found, with their real cosine distance to the question. A chunk removed since the scan
    is absent from the answer (nothing is invented for it)."""
    page = collection.get(ids=list(wanted.values()), include=["documents", "metadatas", "embeddings"])
    embeddings = page.get("embeddings")
    if embeddings is None:
        raise RuntimeError("the vector store returned no embeddings for the chunks found by the lexical search")
    by_id = {chroma_id: (page["documents"][i], page["metadatas"][i], embeddings[i])
             for i, chroma_id in enumerate(page.get("ids") or [])}
    out: Dict[Key, Dict[str, Any]] = {}
    for key, chroma_id in wanted.items():
        if chroma_id in by_id:
            text, meta, embedding = by_id[chroma_id]
            out[key] = _chunk_item(text, meta, cosine_distance(query_embedding, [float(x) for x in embedding]))
    return out


def retrieve_relevant_chunks(
    query: str,
    collection_name: str = "document_chunks",
    top_k: int = 4,
    document_names: Optional[List[str]] = None,
    document_ids: Optional[List[str]] = None,
    mode: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Retrieval of the most relevant chunks, optionally restricted to the session's documents.
    `page_number` and `document_name` are exposed both at the root of each result and inside `metadata`.

    `document_ids` is the safe scope: file names are not unique across users sharing the index. An explicit
    empty list means "no documents" and returns [] (it never widens to the whole collection). It cannot be
    combined with `document_names`. `document_names` is the legacy filter and matches by display name.

    `mode` (ADR 0017): `"dense"` is the vector search alone; `"hybrid"` fuses it with a lexical BM25 search over the same
    scope (Reciprocal Rank Fusion), so a chunk holding the exact code, article or protocol number the question names is
    not missed. `None` reads `RAG_RETRIEVAL_MODE` (default `hybrid`). The result shape is the same in both modes. A
    failing dense query is logged and returns [] as it always did; a failing lexical search raises.
    """
    if not query or not query.strip():
        raise ValueError("Retrieval query cannot be empty.")
    if mode is not None and (not isinstance(mode, str) or mode not in RETRIEVAL_MODES):
        raise ValueError(f"mode must be one of {', '.join(RETRIEVAL_MODES)} (got {mode!r}).")
    if document_ids is not None:
        if document_names:
            raise ValueError("Pass either document_names or document_ids, not both.")
        if any(not isinstance(i, str) or not i.strip() for i in document_ids):
            raise ValueError("document_ids must contain only non-empty strings.")
        if not document_ids:
            return []

    # an explicit "dense" needs no hybrid setting, so a malformed RAG_RRF_K or RAG_HYBRID_POOL cannot break the escape hatch
    settings = None if mode == "dense" else get_rag_retrieval_settings()
    hybrid = settings is not None and (settings.mode if mode is None else mode) == "hybrid"

    collection = get_chroma_collection(collection_name)
    total_count = collection.count()
    if total_count == 0:
        return []

    query_embedding = get_batch_embeddings([query])[0]

    # build the metadata filter from the active documents (when given)
    where_filter = None
    if document_ids:
        if len(document_ids) == 1:
            where_filter = {"document_id": document_ids[0]}
        else:
            where_filter = {"document_id": {"$in": list(document_ids)}}
    elif document_names:
        if len(document_names) == 1:
            where_filter = {"document_name": document_names[0]}
        else:
            where_filter = {"document_name": {"$in": document_names}}

    pool = candidate_pool(top_k, settings.pool) if settings is not None and hybrid else top_k
    effective_k = min(pool, total_count)

    try:
        results = collection.query(
            query_embeddings=[query_embedding],
            n_results=effective_k,
            where=where_filter,
            include=["documents", "metadatas", "distances"]
        )
    except Exception as e:
        logger.warning("retrieval_query_failed error=%s", e)
        return []

    retrieved_chunks: List[Dict[str, Any]] = []
    dense_keys: List[Key] = []
    if results and results.get("documents") and results["documents"][0]:
        docs = results["documents"][0]
        metas = results["metadatas"][0] if results.get("metadatas") else [{}] * len(docs)
        dists = results["distances"][0] if results.get("distances") else [0.0] * len(docs)
        ids = results["ids"][0] if results.get("ids") else [None] * len(docs)

        for doc_text, meta, dist, chroma_id in zip(docs, metas, dists, ids):
            retrieved_chunks.append(_chunk_item(doc_text, meta, dist))
            dense_keys.append(_key(chroma_id, meta))

    if not hybrid:
        return retrieved_chunks

    scorer, ids_by_key = _lexical_scan(collection, query, where_filter)
    assert settings is not None                  # hybrid implies the settings were read
    chosen = fuse(dense_keys, scorer.finish(pool), top_k, k=settings.rrf_k)
    found: Dict[Key, Dict[str, Any]] = dict(zip(dense_keys, retrieved_chunks))
    only_lexical = {key: ids_by_key[key] for key in chosen if key not in found}
    if only_lexical:
        found.update(_fetch_with_distance(collection, only_lexical, query_embedding))
    return [found[key] for key in chosen if key in found]
