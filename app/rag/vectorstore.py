import logging
import os
from typing import List, Dict, Any, Optional
import chromadb
from chromadb.api import ClientAPI

from app.config import get_chroma_server

logger = logging.getLogger(__name__)

# مسیر ذخیره‌سازی داده‌های وکتور دیتابیس در ریشه پروژه
CHROMA_DATA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "chroma_data")


def get_chroma_client() -> ClientAPI:
    """The Chroma client: the local persistent store under `chroma_data/`, or the server of `CHROMA_SERVER_URL` when it
    is set (ADR 0006: needed as soon as several processes write). A server that cannot be reached raises; the local
    store is never used in its place."""
    server = get_chroma_server()
    if server is not None:
        host, port, ssl = server
        return chromadb.HttpClient(host=host, port=port, ssl=ssl)
    os.makedirs(CHROMA_DATA_PATH, exist_ok=True)
    return chromadb.PersistentClient(path=CHROMA_DATA_PATH)


def get_or_create_collection(collection_name: str = "document_chunks"):
    """دریافت یا ساخت کالکشن برای ذخیره چانک‌ها و بردارها با معیار شباهت کسینوسی."""
    client = get_chroma_client()
    return client.get_or_create_collection(
        name=collection_name,
        metadata={"hnsw:space": "cosine"}
    )


# معادل‌سازی برای حفظ ۱۰۰٪ سازگاری رو به عقب و جلوگیری از بروز هرگونه ImportError
get_chroma_collection = get_or_create_collection


def store_chunks_in_chromadb(
    chunks: List[Dict[str, Any]],
    embeddings: List[List[float]],
    collection_name: str = "document_chunks"
) -> int:
    """
    ذخیره قطعات متنی، متادیتا، شناسه و بردارهای امبدینگ در ChromaDB.
    خروجی: تعداد رکوردهای ذخیره شده.
    """
    if len(chunks) != len(embeddings):
        raise ValueError("Number of chunks and embeddings must match exactly.")

    if not chunks:
        return 0

    collection = get_or_create_collection(collection_name)

    ids = [chunk["chunk_id"] for chunk in chunks]
    documents = [chunk["text"] for chunk in chunks]
    metadatas: List[Dict[str, Any]] = []
    for chunk in chunks:
        meta: Dict[str, Any] = {
            "document_name": chunk.get("document_name", "unknown"),
            "page_number": int(chunk.get("page_number", 0)),
            "char_length": int(chunk.get("char_length", len(chunk["text"])))
        }
        if chunk.get("document_id"):          # identity of the upload; absent on legacy chunks
            meta["document_id"] = chunk["document_id"]
        if chunk.get("chunk_index") is not None:       # position in the upload; absent on chunks stored before ADR 0015
            position = chunk["chunk_index"]
            if isinstance(position, bool) or not isinstance(position, int) or position < 0:
                raise ValueError(f"chunk_index must be a whole number from 0 (got {position!r}).")
            meta["chunk_index"] = position
        metadatas.append(meta)

    collection.upsert(
        ids=ids,
        embeddings=embeddings,
        documents=documents,
        metadatas=metadatas
    )

    return len(ids)


def remove_document_from_chromadb(
    document_name: Optional[str] = None,
    collection_name: str = "document_chunks",
    *,
    document_id: Optional[str] = None,
) -> None:
    """Delete the chunks of one document from ChromaDB.

    With `document_id` the delete is strictly by id: another upload with the same file name is never
    touched, and a failure never falls back to the name. Without it the legacy by-name delete runs, which
    removes every chunk carrying that display name. At least one of the two must be a non-empty string.
    """
    if document_id is not None:
        if not document_id.strip():
            raise ValueError("remove_document_from_chromadb needs a non-empty document_name or document_id")
        where: Dict[str, Any] = {"document_id": document_id}
        context = f"document_id={document_id}"
    elif document_name is not None and document_name.strip():
        where = {"document_name": document_name}
        context = f"document={document_name}"
    else:
        raise ValueError("remove_document_from_chromadb needs a non-empty document_name or document_id")
    try:
        collection = get_or_create_collection(collection_name)
        collection.delete(where=where)
    except Exception as e:
        logger.warning("chroma_delete_failed %s error=%s", context, e)


def clear_chroma_collection(collection_name: str = "document_chunks") -> None:
    """پاک‌سازی کامل کالکشن برداری با کلاینت اصلی در صورت خالی شدن تمامی اسناد."""
    try:
        client = get_chroma_client()
        client.delete_collection(name=collection_name)
    except Exception:
        pass