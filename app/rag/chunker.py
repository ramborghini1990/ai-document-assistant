import uuid
from typing import List, Dict, Any, Optional
from app.config import RAG_CHUNK_SIZE, RAG_CHUNK_OVERLAP


def split_text_into_chunks(
    pages_data: List[Dict[str, Any]],
    document_name: str,
    chunk_size: int = RAG_CHUNK_SIZE,
    chunk_overlap: int = RAG_CHUNK_OVERLAP,
    document_id: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Split document pages into chunks using the central settings.

    `document_id` (optional) is the identity of the upload and is stamped on every chunk; `document_name`
    stays a display name only. Together with it every chunk gets its `chunk_index`: the position among the chunks of
    this upload, which is the position PostgreSQL stores too (ADR 0015). Without a `document_id` the chunk shape is
    exactly the legacy one.
    """
    if chunk_size <= chunk_overlap:
        raise ValueError("chunk_size must be strictly greater than chunk_overlap.")
    if document_id is not None and not document_id.strip():
        raise ValueError("document_id must be a non-empty string when given.")

    chunks = []
    step = chunk_size - chunk_overlap

    for page in pages_data:
        page_num = page["page_number"]
        text = page["text"]

        if not text:
            continue

        if len(text) <= chunk_size:
            chunks.append({
                "chunk_id": str(uuid.uuid4()),
                "document_name": document_name,
                "page_number": page_num,
                "text": text,
                "char_length": len(text)
            })
            continue

        start = 0
        while start < len(text):
            end = start + chunk_size
            chunk_content = text[start:end].strip()

            if chunk_content:
                chunks.append({
                    "chunk_id": str(uuid.uuid4()),
                    "document_name": document_name,
                    "page_number": page_num,
                    "text": chunk_content,
                    "char_length": len(chunk_content)
                })

            start += step

    if document_id is not None:
        for position, chunk in enumerate(chunks):
            chunk["document_id"] = document_id
            chunk["chunk_index"] = position

    return chunks