"""The only module that wraps the legacy model, vector-index and SQLite helpers behind the service ports.

Every SDK-backed import is lazy (inside the method), so importing `app.services.*` never loads `google.genai` or
`chromadb`: an API process or a worker pays for the SDK only when it really calls a model or the index.
When `app/ai/providers/` exists (Phase 3) the model adapters here are replaced; no service changes.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from app.database import database as legacy_db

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
    def __init__(self, collection_name: str = COLLECTION) -> None:
        self._collection = collection_name

    def add_chunks(self, chunks: Sequence[Dict[str, Any]], embeddings: Sequence[Sequence[float]]) -> int:
        from app.rag.vectorstore import store_chunks_in_chromadb
        return store_chunks_in_chromadb(list(chunks), [list(e) for e in embeddings], collection_name=self._collection)

    def remove_document(self, document_id: str) -> None:
        from app.rag.vectorstore import remove_document_from_chromadb
        remove_document_from_chromadb(collection_name=self._collection, document_id=document_id)

    def count_chunks(self, document_id: str) -> int:
        from app.rag.vectorstore import get_chroma_collection
        found = get_chroma_collection(self._collection).get(where={"document_id": document_id}, include=[])
        return len(found["ids"])

    def retrieve(self, query: str, document_ids: Sequence[str], top_k: int) -> List[Dict[str, Any]]:
        from app.rag.retriever import retrieve_relevant_chunks
        return retrieve_relevant_chunks(query=query, collection_name=self._collection, top_k=top_k,
                                        document_ids=list(document_ids))


# ----------------------------------------------------------------------------- legacy SQLite tables
# users / conversations / messages / company_profile have no repository and no tenant column yet (ADR 0001 follow-ups).
def create_user() -> str:
    return legacy_db.create_user()


def ensure_user(user_id: str) -> None:
    legacy_db.ensure_user(user_id)


def create_conversation(user_id: str) -> str:
    return legacy_db.create_conversation(user_id)


def conversation_owner(conversation_id: str) -> Optional[str]:
    return legacy_db.get_conversation_owner(conversation_id)


def save_message(conversation_id: str, role: str, content: str) -> str:
    return legacy_db.save_message(conversation_id, role, content)


def conversation_history(conversation_id: str) -> List[Dict[str, Any]]:
    return legacy_db.get_conversation_history(conversation_id)


def load_company_profile() -> Dict[str, Any]:
    return legacy_db.get_company_profile()


def save_company_profile(company_name: str, vat_number: str, address: str, rsga_name: str,
                         technical_director: str) -> None:
    legacy_db.update_company_profile(company_name, vat_number, address, rsga_name, technical_director)
