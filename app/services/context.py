"""`ServiceContext`: everything a use-case needs, injected. No Streamlit, no globals."""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Callable, Optional

from app.services.ports import AnswerGenerator, DocumentLoader, Embedder, ExtractFn, VectorIndex
from app.storage.factory import Repositories


@dataclass(frozen=True)
class ServiceContext:
    """`tenant_id=None` means the configured default tenant (ADR-012). `reviewer_id` is the audit identity: it
    defaults to `user_id`, an anonymous per-session id that stands in until SSO / RBAC exists (Phase 2)."""

    repos: Repositories
    loader: DocumentLoader
    embedder: Embedder
    index: VectorIndex
    answers: AnswerGenerator
    extract_fn: ExtractFn
    user_id: str = ""
    reviewer_id: str = ""
    tenant_id: Optional[str] = None
    today: Callable[[], date] = date.today
    now: Callable[[], datetime] = datetime.now

    def for_user(self, user_id: str) -> "ServiceContext":
        return replace(self, user_id=user_id, reviewer_id=user_id)
