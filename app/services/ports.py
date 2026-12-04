"""Ports: the narrow interfaces services use to reach models and the vector index.

Real implementations wrap today's modules in `adapters.py`; tests inject fakes. `app/ai/providers/` (Phase 3)
will replace the adapters without touching a service.
"""
from __future__ import annotations

from typing import Any, BinaryIO, Dict, List, Optional, Protocol, Sequence

Page = Dict[str, Any]
Chunk = Dict[str, Any]


class DocumentLoader(Protocol):
    def load(self, file: Any, filename: str) -> List[Page]:
        """Pages of the file as `{page_number, text, ...}` dicts. Raises when the file cannot be read."""
        ...


class Embedder(Protocol):
    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        """One vector per text, in order."""
        ...


class VectorIndex(Protocol):
    """`tenant_id=None` means the configured default tenant; a blank value raises (ADR 0008)."""

    def add_chunks(self, chunks: Sequence[Chunk], embeddings: Sequence[Sequence[float]], *,
                   tenant_id: Optional[str] = None) -> int: ...

    def remove_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        """Delete the chunks of this upload id only. Never by file name."""
        ...

    def count_chunks(self, document_id: str, *, tenant_id: Optional[str] = None) -> int: ...

    def retrieve(self, query: str, document_ids: Sequence[str], top_k: int, *,
                 tenant_id: Optional[str] = None) -> List[Chunk]:
        """Most relevant chunks restricted to these upload ids. An empty id list returns nothing."""
        ...


class AnswerGenerator(Protocol):
    def answer(self, prompt: str) -> str:
        """Raises on failure; never returns a sentinel string."""
        ...


class ExtractFn(Protocol):
    """Signature of `app.extraction.extractor.extract_structured_data` as `run_batch_extraction` calls it."""

    def __call__(self, pages: List[Page], schema_name: str, *, module_id: Optional[str] = None,
                 source_document: str = "", source_document_id: Optional[str] = None) -> Dict[str, Any]: ...


class JobQueue(Protocol):
    """Hands a created job to whatever runs it (ADR 0003). The message is only the ids: the runner reads everything
    else (kind, params, requester) from the stored job, so nothing here can widen what a job may do."""

    def enqueue(self, job_id: str, tenant_id: str) -> None:
        """`tenant_id` is already resolved (never `None`). Raises `JobsUnavailable` when the job cannot be handed over."""
        ...


class UploadStaging(Protocol):
    """Where the bytes of an uploaded file wait for the job that ingests them (tenant-scoped, keyed by job id)."""

    def put(self, tenant_id: str, job_id: str, source: BinaryIO) -> int:
        """Copy `source` (from its start) and return the byte count. A failed copy leaves nothing behind."""
        ...

    def open(self, tenant_id: str, job_id: str) -> BinaryIO:
        """Raises `NotFound` when nothing is staged for this tenant and job."""
        ...

    def delete(self, tenant_id: str, job_id: str) -> None:
        """Idempotent."""
        ...
