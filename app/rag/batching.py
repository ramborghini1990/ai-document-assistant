"""Deterministic planning of embedding sub-batches (pure: stdlib only, no model, no clock)."""
from __future__ import annotations

from typing import List, Sequence, Tuple

BatchRange = Tuple[int, int]            # half-open [start, stop) positions in the list of texts


def _limit(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} limit must be a whole number of at least 1 (got {value!r}).")
    return value


def plan_batches(texts: Sequence[str], max_items: int, max_chars: int) -> List[BatchRange]:
    """Consecutive ranges that cover every text exactly once, in order.

    A range holds at most `max_items` texts and at most `max_chars` characters in total, except that a text longer
    than `max_chars` on its own is a range of one: it is never truncated, dropped or merged away, and the service
    decides what to do with it.
    """
    items, chars = _limit("max_items", max_items), _limit("max_chars", max_chars)
    ranges: List[BatchRange] = []
    start, used = 0, 0
    for position, text in enumerate(texts):
        size = len(text)
        if position > start and (position - start >= items or used + size > chars):
            ranges.append((start, position))
            start, used = position, 0
        used += size
    if len(texts) > start:
        ranges.append((start, len(texts)))
    return ranges


def split_batch(batch: BatchRange) -> Tuple[BatchRange, BatchRange]:
    """The two halves of a range, the first one being the larger when the size is odd."""
    start, stop = batch
    if stop - start < 2:
        raise ValueError("a single-text batch cannot be split")
    middle = start + (stop - start + 1) // 2
    return (start, middle), (middle, stop)
