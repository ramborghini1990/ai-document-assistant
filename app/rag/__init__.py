"""RAG helpers. `build_document_structured_context` stays importable from here for old callers, but it is resolved on
first use: importing it eagerly made this package depend on `app.ai.prompts`, which itself imports `app.rag` (ADR 0015)."""
from typing import Any

__all__ = ["build_document_structured_context"]


def __getattr__(name: str) -> Any:
    if name == "build_document_structured_context":
        from app.ai.prompts import build_document_structured_context
        return build_document_structured_context
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
