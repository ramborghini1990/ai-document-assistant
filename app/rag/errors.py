"""Typed embedding failures (stdlib only, so a service can catch them without importing a model SDK).

They subclass `RuntimeError` on purpose: `get_batch_embeddings` raised a plain `RuntimeError` before, and every existing
handler keeps working. When `app/ai/providers/` exists (Phase 3) they are renamed `ProviderRateLimited` and friends.
"""
from __future__ import annotations

from typing import Optional


class EmbeddingRateLimited(RuntimeError):
    """Every key is rate limited or the service is busy. `retry_after_seconds` is what the service said, or `None`
    when it said nothing: a wait is never invented from the message of another error."""

    def __init__(self, message: str, retry_after_seconds: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class EmbeddingPayloadTooLarge(RuntimeError):
    """The request was refused for its size. The caller may send fewer texts; it never truncates one."""
