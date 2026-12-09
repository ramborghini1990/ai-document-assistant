"""The only module that wraps the legacy model and vector-index helpers (and the PostgreSQL chunk store) behind the
service ports.

Every SDK-backed import is lazy (inside the method), so importing `app.services.*` never loads `google.genai` or
`chromadb`: an API process or a worker pays for the SDK only when it really calls a model or the index.
When `app/ai/providers/` exists (Phase 3) the model adapters here are replaced; no service changes.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.config import get_rag_retrieval_settings
from app.rag.hybrid import SCAN_PAGE_SIZE, LexicalHit, LexicalScorer, candidate_pool, fuse
from app.services.ports import Embedder
from app.storage.errors import DocumentsNotIndexed
from app.storage.pg_vectors import PostgresChunkStore
from app.storage.protocols import ChunkMatch
from app.storage.tenancy import resolve_tenant

COLLECTION = "document_chunks"


class LegacyDocumentLoader:
    def load(self, file: Any, filename: str) -> List[Dict[str, Any]]:
        from app.rag.loader import load_document_content
        return load_document_content(file, filename)


class GeminiEmbedder:
    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        from app.rag.embeddings import get_batch_embeddings
        return get_batch_embeddings(list(texts))


class GeminiAnswerGenerator:
    def answer(self, prompt: str) -> str:
        from app.ai.gemini import generate_answer
        return generate_answer(prompt)


class LegacyExtractor:
    """`extract_structured_data` behind the `ExtractFn` port (the model call itself stays inside the extractor)."""

    def __call__(self, pages: List[Dict[str, Any]], schema_name: str, *, module_id: Optional[str] = None,
                 source_document: str = "", source_document_id: Optional[str] = None) -> Dict[str, Any]:
        from app.extraction.extractor import extract_structured_data
        return extract_structured_data(pages, schema_name, module_id=module_id, source_document=source_document,
                                       source_document_id=source_document_id)


class ChromaVectorIndex:
    """The local / Chroma-server index of SQLite installs. Those are single-company: `tenant_id` is validated and not
    stored, so chunks written earlier stay visible. Tenant isolation of vectors needs PostgreSQL (ADR 0008)."""

    def __init__(self, collection_name: str = COLLECTION) -> None:
        self._collection = collection_name

    def add_chunks(self, chunks: Sequence[Dict[str, Any]], embeddings: Sequence[Sequence[float]], *,
                   tenant_id: Optional[str] = None) -> int:
        resolve_tenant(tenant_id)
        from app.rag.vectorstore import store_chunks_in_chromadb
        return store_chunks_in_chromadb(list(chunks), [list(e) for e in embeddings], collection_name=self._collection)

    def remove_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        resolve_tenant(tenant_id)
        from app.rag.vectorstore import remove_document_from_chromadb
        remove_document_from_chromadb(collection_name=self._collection, document_id=document_id)

    def count_chunks(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        resolve_tenant(tenant_id)
        from app.rag.vectorstore import get_chroma_collection
        found = get_chroma_collection(self._collection).get(where={"document_id": document_id}, include=[])
        return len(found["ids"])

    def retrieve(self, query: str, document_ids: Sequence[str], top_k: int, *,
                 tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        resolve_tenant(tenant_id)
        from app.rag.retriever import retrieve_relevant_chunks
        return retrieve_relevant_chunks(query=query, collection_name=self._collection, top_k=top_k,
                                        document_ids=list(document_ids))


def _as_chunk(match: ChunkMatch) -> Dict[str, Any]:
    """The result shape of `retrieve_relevant_chunks`, which the prompt builder reads."""
    metadata = {"document_name": match.filename, "page_number": match.page_number, "char_length": len(match.text),
                "document_id": match.document_id, "chunk_index": match.chunk_index}
    return {"text": match.text, "metadata": metadata, "page_number": match.page_number,
            "document_name": match.filename, "document_id": match.document_id, "chunk_index": match.chunk_index,
            "distance": match.distance}


class PgVectorIndex:
    """The vector index of PostgreSQL installs (ADR 0008): tenant-scoped, in the database of the repositories. `model`
    names the embedding model of `embedder`. Every failure raises; nothing falls back to Chroma or to an empty result."""

    def __init__(self, store: PostgresChunkStore, embedder: Embedder, model: str) -> None:
        self._store = store
        self._embedder = embedder
        self._model = model

    def add_chunks(self, chunks: Sequence[Dict[str, Any]], embeddings: Sequence[Sequence[float]], *,
                   tenant_id: Optional[str] = None) -> int:
        return self._store.save(list(chunks), [list(e) for e in embeddings], model=self._model, tenant_id=tenant_id)

    def remove_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        self._store.remove_document(document_id, tenant_id=tenant_id)

    def count_chunks(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        return self._store.count(document_id, model=self._model, tenant_id=tenant_id)

    def retrieve(self, query: str, document_ids: Sequence[str], top_k: int, *,
                 tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Raises `DocumentsNotIndexed` when a live document of the scope has no vectors of this model, before the model
        call that embeds the query.

        `RAG_RETRIEVAL_MODE=hybrid` (the default, ADR 0017) fuses the vector search with a lexical BM25 search over the
        text of the same documents (Reciprocal Rank Fusion), so a chunk holding the exact code, article or protocol number
        of the question is not missed; `dense` is the vector search alone. The query is embedded once either way, and a
        failure of any leg raises."""
        if not query or not query.strip():
            raise ValueError("Retrieval query cannot be empty.")
        ids = list(document_ids)
        if not ids:
            return []
        settings = get_rag_retrieval_settings()
        missing = self._store.unindexed(ids, model=self._model, tenant_id=tenant_id)
        if missing:
            raise DocumentsNotIndexed("Documenti non ancora indicizzati per la ricerca semantica (ID: "
                                      f"{', '.join(missing)}). Rimuovili e caricali di nuovo.")
        vector = self._embedder.embed([query])[0]
        if not settings.hybrid:
            found = self._store.search(vector, ids, top_k, model=self._model, tenant_id=tenant_id)
            return [_as_chunk(match) for match in found]
        pool = candidate_pool(top_k, settings.pool)
        dense = self._store.search(vector, ids, pool, model=self._model, tenant_id=tenant_id)
        hits = self._lexical(query, ids, pool, tenant_id)
        dense_keys = [(m.document_id, m.chunk_index) for m in dense]
        chosen = fuse(dense_keys, hits, top_k, k=settings.rrf_k)
        known = {(m.document_id, m.chunk_index): m for m in dense}
        only_lexical = [key for key in chosen if key not in known]
        if only_lexical:       # found by the text alone: fetched with their real distance, never given an invented one
            known.update({(m.document_id, m.chunk_index): m for m in self._store.fetch_matches(
                vector, only_lexical, model=self._model, tenant_id=tenant_id)})
        return [_as_chunk(known[key]) for key in chosen if key in known]

    def _lexical(self, query: str, ids: List[str], pool: int, tenant_id: Optional[str]) -> List[LexicalHit]:
        """Stream the text of every chunk of these documents through BM25, one keyset page at a time."""
        scorer = LexicalScorer(query)
        after: Optional[Tuple[str, int]] = None
        while True:
            page = self._store.scan_text(ids, model=self._model, limit=SCAN_PAGE_SIZE, after=after, tenant_id=tenant_id)
            for chunk in page:
                scorer.add((chunk.document_id, chunk.chunk_index), chunk.text)
            if len(page) < SCAN_PAGE_SIZE:
                return scorer.finish(pool)
            after = (page[-1].document_id, page[-1].chunk_index)
