"""Embedding of a document's chunks in size-bounded sub-batches (ADR 0015).

The retry policy of the embedding model lives here, in the caller, as `app/ai/CLAUDE.md` requires: the provider raises
typed errors and never sleeps.

- Sub-batches follow `EMBED_BATCH_MAX_ITEMS` / `EMBED_BATCH_MAX_CHARS` (`app.rag.batching`). A batch refused for its size
  is split in two, down to a single text; a single text that is still refused fails the call: nothing is cut or skipped.
- A rate limit is waited out with a deterministic back-off (2, 4, 8 ... seconds, at most 60), or for exactly what the
  service asked. A wait that does not fit the remaining budget is not started: the typed error propagates. The budget is
  `EMBED_RATE_LIMIT_MAX_WAIT_SECONDS`, and never more than half of the job's stale window, so a waiting job is not
  declared lost. Waits are slept in short slices and reported on each one, so the job heartbeat keeps moving.
- Any other failure propagates at once, unchanged: it is not retried.
- What comes back is checked, never repaired: one vector per text, one dimension for all of them.
- Quota (ADR 0021): every request is one `embedding` unit, taken before the call and given back when it fails, so retries and
  split batches count only the requests that were answered. The whole plan is checked once before the first request.

Everything is held in memory until the last batch is done, so the caller persists all of it or nothing.
"""
from __future__ import annotations

import logging
from collections import deque
from typing import Callable, Deque, List, Optional, Sequence

from app.config import get_embed_batch_settings
from app.domain.quota import QuotaKind
from app.rag.batching import BatchRange, plan_batches, split_batch
from app.rag.errors import EmbeddingPayloadTooLarge, EmbeddingRateLimited
from app.services import quota
from app.services.context import ServiceContext

logger = logging.getLogger(__name__)

# (texts embedded, texts in all, seconds being waited for a rate limit or None)
ProgressFn = Callable[[int, int, Optional[float]], None]

_FIRST_WAIT_SECONDS = 2.0
_MAX_BACKOFF_SECONDS = 60.0
_SLEEP_SLICE_SECONDS = 10.0


class _WaitBudget:
    """Seconds of waiting left for the whole ingestion."""

    def __init__(self, seconds: float) -> None:
        self.left = seconds


def embed_texts(ctx: ServiceContext, texts: Sequence[str], on_progress: Optional[ProgressFn] = None) -> List[List[float]]:
    """One vector per text, in order. Raises `EmbeddingPayloadTooLarge` for a single text the model refuses,
    `EmbeddingRateLimited` when the waiting budget or the attempts are used up, `RuntimeError` for a wrong answer, and
    whatever else the embedder raises, unchanged."""
    total = len(texts)
    if total == 0:
        return []
    settings = get_embed_batch_settings()
    report: ProgressFn = on_progress or (lambda done, count, waiting: None)
    budget = _WaitBudget(float(min(settings.rate_limit_max_wait_seconds, max(1, ctx.job_stale_seconds // 2))))
    pending: Deque[BatchRange] = deque(plan_batches(texts, settings.max_items, settings.max_chars))
    quota.require_available(ctx, QuotaKind.EMBEDDING, len(pending))      # refuse before any request, not halfway
    vectors: List[List[float]] = []
    dimension = 0

    while pending:
        start, stop = pending.popleft()
        batch = list(texts[start:stop])
        try:
            got = _embed_with_backoff(ctx, batch, settings.rate_limit_attempts, budget, len(vectors), total, report)
        except EmbeddingPayloadTooLarge as refused:
            if stop - start < 2:
                raise EmbeddingPayloadTooLarge(
                    f"text {start} ({len(batch[0])} characters) is refused for its size even alone") from refused
            left, right = split_batch((start, stop))
            logger.info("embedding_batch_split size=%s", stop - start)
            pending.appendleft(right)
            pending.appendleft(left)
            continue
        if len(got) != len(batch):
            raise RuntimeError(f"the embedder returned {len(got)} vectors for {len(batch)} texts")
        for vector in got:
            if not vector or (dimension and len(vector) != dimension):
                raise RuntimeError("the embedder returned vectors of a different dimension within one document")
            dimension = len(vector)
        vectors.extend(list(v) for v in got)
        report(len(vectors), total, None)
    return vectors


def _embed_with_backoff(ctx: ServiceContext, batch: List[str], attempts: int, budget: _WaitBudget, done: int,
                        total: int, report: ProgressFn) -> List[List[float]]:
    """One batch, retried while the service is rate limited and the attempts and the waiting budget allow it."""
    attempt = 0
    while True:
        try:
            with quota.metered(ctx, QuotaKind.EMBEDDING):     # one unit per answered request; a refused one is given back
                return ctx.embedder.embed(batch)
        except EmbeddingRateLimited as busy:
            attempt += 1
            wait = busy.retry_after_seconds
            if wait is None:
                wait = min(_FIRST_WAIT_SECONDS * 2 ** (attempt - 1), _MAX_BACKOFF_SECONDS)
            if attempt >= attempts or wait > budget.left:
                raise
            budget.left -= wait
            logger.warning("embedding_rate_limited wait_s=%s attempt=%s/%s", wait, attempt, attempts)
            _wait(ctx, wait, done, total, report)


def _wait(ctx: ServiceContext, seconds: float, done: int, total: int, report: ProgressFn) -> None:
    left = seconds
    while left > 0:
        piece = min(left, _SLEEP_SLICE_SECONDS)
        report(done, total, piece)
        ctx.sleep(piece)
        left -= piece
