"""Adaptive embedding of a document's chunks (ADR 0015): size-bounded sub-batches, a split on a size refusal, a bounded
and deterministic wait on a rate limit, and checks on what comes back. Scripted fakes, no network, no real sleep."""
import dataclasses
from typing import List

import pytest

from app.rag.errors import EmbeddingPayloadTooLarge, EmbeddingRateLimited
from app.services.embedding_batches import embed_texts


class Clock:
    """Stands in for `time.sleep`: it records the waits and never waits."""

    def __init__(self) -> None:
        self.waits: List[float] = []

    def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ectx(ctx, clock, monkeypatch):
    for name in ("EMBED_BATCH_MAX_ITEMS", "EMBED_BATCH_MAX_CHARS", "EMBED_RATE_LIMIT_ATTEMPTS",
                 "EMBED_RATE_LIMIT_MAX_WAIT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    return dataclasses.replace(ctx, sleep=clock)


def _texts(n: int) -> List[str]:
    return [f"testo {i}" for i in range(n)]


# ----------------------------------------------------------------------------- batching and order
@pytest.mark.offline
def test_a_small_input_is_one_call(ectx, fakes):
    assert len(embed_texts(ectx, _texts(5))) == 5 and fakes.embedder.sizes == [5]


@pytest.mark.offline
def test_no_texts_make_no_call(ectx, fakes):
    assert embed_texts(ectx, []) == [] and fakes.embedder.calls == 0


@pytest.mark.offline
def test_many_texts_go_in_bounded_calls_and_in_order(ectx, fakes, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "40")
    texts = _texts(250)
    assert len(embed_texts(ectx, texts)) == 250
    assert fakes.embedder.sizes == [40, 40, 40, 40, 40, 40, 10] and fakes.embedder.seen == texts


# ----------------------------------------------------------------------------- a size refusal splits, never truncates
@pytest.mark.offline
def test_payload_too_large_splits_in_two_and_keeps_every_text_in_order(ectx, fakes):
    fakes.embedder.max_texts = 3
    texts = _texts(10)
    assert len(embed_texts(ectx, texts)) == 10
    assert fakes.embedder.seen == texts and max(s for s in fakes.embedder.sizes[1:]) <= 10
    assert fakes.embedder.sizes[0] == 10 and fakes.embedder.sizes[1] == 5     # the first refusal halves the batch


@pytest.mark.offline
def test_a_single_text_refused_for_its_size_fails_without_cutting_it(ectx, fakes):
    fakes.embedder.max_chars = 20
    texts = ["breve", "x" * 500, "altro"]
    with pytest.raises(EmbeddingPayloadTooLarge, match="text 1"):
        embed_texts(ectx, texts)
    assert all(len(t) <= 20 for t in fakes.embedder.seen)          # nothing longer was ever sent, nothing was shortened


# ----------------------------------------------------------------------------- rate limits: bounded, deterministic wait
@pytest.mark.offline
def test_a_rate_limit_backs_off_then_succeeds(ectx, fakes, clock):
    fakes.embedder.script = [EmbeddingRateLimited("busy"), EmbeddingRateLimited("busy")]
    assert len(embed_texts(ectx, _texts(4))) == 4
    assert clock.waits == [2, 4] and fakes.embedder.sizes == [4, 4, 4]       # deterministic: no jitter


@pytest.mark.offline
def test_the_wait_the_service_asked_for_is_used_when_given(ectx, fakes, clock):
    fakes.embedder.script = [EmbeddingRateLimited("busy", retry_after_seconds=7.5)]
    embed_texts(ectx, _texts(2))
    assert sum(clock.waits) == 7.5


@pytest.mark.offline
def test_long_waits_are_slept_in_short_slices(ectx, fakes, clock):
    fakes.embedder.script = [EmbeddingRateLimited("busy", retry_after_seconds=35)]
    embed_texts(ectx, _texts(2))
    assert max(clock.waits) <= 10 and sum(clock.waits) == 35


@pytest.mark.offline
def test_exhausted_attempts_raise_the_typed_error(ectx, fakes, clock, monkeypatch):
    monkeypatch.setenv("EMBED_RATE_LIMIT_ATTEMPTS", "3")
    fakes.embedder.script = [EmbeddingRateLimited("busy")] * 5
    with pytest.raises(EmbeddingRateLimited):
        embed_texts(ectx, _texts(2))
    assert fakes.embedder.calls == 3 and clock.waits == [2, 4]


@pytest.mark.offline
def test_the_total_wait_never_exceeds_half_the_stale_window(ectx, fakes, clock):
    ctx = dataclasses.replace(ectx, job_stale_seconds=20)               # half is 10 seconds
    fakes.embedder.script = [EmbeddingRateLimited("busy", retry_after_seconds=60)]
    with pytest.raises(EmbeddingRateLimited):
        embed_texts(ctx, _texts(2))
    assert clock.waits == [] and fakes.embedder.calls == 1             # a wait that does not fit is not started


@pytest.mark.offline
def test_the_configured_total_wait_is_a_ceiling_too(ectx, fakes, clock, monkeypatch):
    monkeypatch.setenv("EMBED_RATE_LIMIT_MAX_WAIT_SECONDS", "5")
    fakes.embedder.script = [EmbeddingRateLimited("busy")] * 3          # waits would be 2, 4: the second does not fit
    with pytest.raises(EmbeddingRateLimited):
        embed_texts(ectx, _texts(2))
    assert clock.waits == [2]


@pytest.mark.offline
def test_waiting_still_reports_progress_so_the_job_heartbeat_moves(ectx, fakes):
    fakes.embedder.script = [EmbeddingRateLimited("busy", retry_after_seconds=25)]
    seen = []
    embed_texts(ectx, _texts(3), lambda done, total, waiting: seen.append((done, total, waiting)))
    waiting = [w for _, _, w in seen if w]
    assert len(waiting) == 3 and all(done == 0 for done, _, w in seen if w) and seen[-1] == (3, 3, None)


@pytest.mark.offline
def test_other_errors_are_not_retried(ectx, fakes, clock):
    fakes.embedder.script = [RuntimeError("embedding service down")]
    with pytest.raises(RuntimeError, match="embedding service down"):
        embed_texts(ectx, _texts(3))
    assert fakes.embedder.calls == 1 and clock.waits == []


# ----------------------------------------------------------------------------- what comes back is checked, never repaired
class _ShortEmbedder:
    def embed(self, texts):
        return [[1.0, 0.0]] * (len(texts) - 1)


@pytest.mark.offline
def test_a_wrong_vector_count_raises(ectx):
    with pytest.raises(RuntimeError, match="1 vectors for 2 texts"):
        embed_texts(dataclasses.replace(ectx, embedder=_ShortEmbedder()), _texts(2))


@pytest.mark.offline
def test_vectors_of_different_dimensions_across_batches_raise(ectx, fakes, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "2")
    fakes.embedder.dimension_of = lambda text: 3 if text in ("testo 0", "testo 1") else 4
    with pytest.raises(RuntimeError, match="dimension"):
        embed_texts(ectx, _texts(4))


@pytest.mark.offline
def test_progress_counts_up_to_the_total_and_never_goes_back(ectx, fakes, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "30")
    seen = []
    embed_texts(ectx, _texts(100), lambda done, total, waiting: seen.append(done))
    assert seen == [30, 60, 90, 100]
