"""Deterministic planning of embedding sub-batches (pure: no model, no clock)."""
import pytest

from app.rag.batching import plan_batches, split_batch


def _covered(ranges, n):
    return [i for start, stop in ranges for i in range(start, stop)] == list(range(n))


@pytest.mark.offline
def test_batches_cover_every_text_once_and_in_order():
    texts = [f"t{i}" * (i % 7 + 1) for i in range(250)]
    ranges = plan_batches(texts, max_items=90, max_chars=10_000)
    assert _covered(ranges, len(texts))
    assert all(stop - start <= 90 for start, stop in ranges)


@pytest.mark.offline
def test_the_item_limit_is_respected():
    assert plan_batches(["a"] * 5, max_items=2, max_chars=1000) == [(0, 2), (2, 4), (4, 5)]


@pytest.mark.offline
def test_the_char_limit_is_respected_for_every_batch_with_more_than_one_text():
    texts = ["x" * 400] * 7
    ranges = plan_batches(texts, max_items=90, max_chars=1000)
    assert ranges == [(0, 2), (2, 4), (4, 6), (6, 7)]
    assert all(sum(len(t) for t in texts[a:b]) <= 1000 for a, b in ranges)


@pytest.mark.offline
def test_a_text_over_the_char_limit_gets_its_own_batch_and_is_never_truncated():
    texts = ["a" * 10, "b" * 5000, "c" * 10]
    assert plan_batches(texts, max_items=90, max_chars=100) == [(0, 1), (1, 2), (2, 3)]


@pytest.mark.offline
def test_no_texts_give_no_batches():
    assert plan_batches([], max_items=90, max_chars=100) == []


@pytest.mark.offline
def test_the_plan_is_deterministic():
    texts = ["x" * (i % 13 + 1) for i in range(300)]
    assert plan_batches(texts, 90, 500) == plan_batches(list(texts), 90, 500)


@pytest.mark.offline
@pytest.mark.parametrize("items, chars", [(0, 100), (-1, 100), (90, 0), (True, 100), (90, 1.5)])
def test_invalid_limits_raise(items, chars):
    with pytest.raises(ValueError, match="limit"):
        plan_batches(["a"], items, chars)


@pytest.mark.offline
def test_split_batch_halves_without_losing_or_reordering_anything():
    left, right = split_batch((10, 15))
    assert left == (10, 13) and right == (13, 15)
    assert split_batch((0, 2)) == ((0, 1), (1, 2))


@pytest.mark.offline
def test_a_single_text_batch_cannot_be_split():
    with pytest.raises(ValueError, match="single"):
        split_batch((4, 5))
