import logging
from typing import List, Dict, Any, Optional
from app.rag.embeddings import get_batch_embeddings
from app.rag.vectorstore import get_chroma_collection

logger = logging.getLogger(__name__)


def retrieve_relevant_chunks(
    query: str,
    collection_name: str = "document_chunks",
    top_k: int = 4,
    document_names: Optional[List[str]] = None,
    document_ids: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """
    Semantic retrieval of the most relevant chunks, optionally restricted to the session's documents.
    `page_number` and `document_name` are exposed both at the root of each result and inside `metadata`.

    `document_ids` is the safe scope: file names are not unique across users sharing the index. An explicit
    empty list means "no documents" and returns [] (it never widens to the whole collection). It cannot be
    combined with `document_names`. `document_names` is the legacy filter and matches by display name.
    """
    if not query or not query.strip():
        raise ValueError("Retrieval query cannot be empty.")
    if document_ids is not None:
        if document_names:
            raise ValueError("Pass either document_names or document_ids, not both.")
        if any(not isinstance(i, str) or not i.strip() for i in document_ids):
            raise ValueError("document_ids must contain only non-empty strings.")
        if not document_ids:
            return []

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

    effective_k = min(top_k, total_count)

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

    retrieved_chunks = []
    if results and results.get("documents") and results["documents"][0]:
        docs = results["documents"][0]
        metas = results["metadatas"][0] if results.get("metadatas") else [{}] * len(docs)
        dists = results["distances"][0] if results.get("distances") else [0.0] * len(docs)

        for doc_text, meta, dist in zip(docs, metas, dists):
            safe_meta = meta if isinstance(meta, dict) else {}
            page_num = safe_meta.get("page_number", "N/A")
            doc_name = safe_meta.get("document_name", "unknown")

            item = {
                "text": doc_text,
                "metadata": safe_meta,
                "page_number": page_num,
                "document_name": doc_name,
                "distance": dist
            }
            if safe_meta.get("document_id"):      # not invented for legacy chunks
                item["document_id"] = safe_meta["document_id"]
            if isinstance(safe_meta.get("chunk_index"), int):      # likewise: absent on chunks stored before ADR 0015
                item["chunk_index"] = safe_meta["chunk_index"]
            retrieved_chunks.append(item)

    return retrieved_chunks