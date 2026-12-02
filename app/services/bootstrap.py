"""Composition root: wires the real repositories and the legacy model / vector adapters.

The UI (and later FastAPI `deps.py`) call `ensure_schema()` on every start and build the context once.
"""
from __future__ import annotations

from app.alerts.store import ensure_alert_tables
from app.database.database import init_db
from app.services.adapters import (ChromaVectorIndex, GeminiAnswerGenerator, GeminiEmbedder, LegacyDocumentLoader,
                                   LegacyExtractor)
from app.services.context import ServiceContext
from app.storage.factory import build_sqlite_repositories
from app.storage.schema import ensure_storage_tables


def ensure_schema() -> None:
    """Idempotent. Also stamps rows written by the legacy writers with the default tenant."""
    init_db()
    ensure_alert_tables()
    ensure_storage_tables()


def build_default_context() -> ServiceContext:
    """The context has no user yet: call `.for_user(user_id)` once the session has one."""
    return ServiceContext(
        repos=build_sqlite_repositories(),
        loader=LegacyDocumentLoader(),
        embedder=GeminiEmbedder(),
        index=ChromaVectorIndex(),
        answers=GeminiAnswerGenerator(),
        extract_fn=LegacyExtractor(),
    )
