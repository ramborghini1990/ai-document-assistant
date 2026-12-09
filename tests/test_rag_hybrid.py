"""`app/rag/hybrid.py` (ADR 0017): deterministic BM25 with identifier-aware terms, Reciprocal Rank Fusion and the anchor
floor. Pure functions, no database, no model."""
import ast
import math
from pathlib import Path

import pytest

from app.rag import hybrid
from app.rag.hybrid import LexicalHit, LexicalScorer, analyze, cosine_distance, extract_anchors, fuse
from app.rag.hybrid import reciprocal_rank_fusion


def _scan(query, texts, limit=10):
    """Keys are ("d", position); returns the hits of a scorer fed with `texts` in order."""
    scorer = LexicalScorer(query)
    for position, text in enumerate(texts):
        scorer.add(("d", position), text)
    return scorer.finish(limit)


def _keys(hits):
    return [h.key[1] for h in hits]


# ----------------------------------------------------------------------------- tokenizer
@pytest.mark.offline
def test_analyze_is_deterministic_and_case_and_accent_insensitive():
    first, length = analyze("Perché è già SCADUTO")
    second, _ = analyze("perche e gia scaduto")
    assert first == second and length == 4
    assert analyze("Perché è già SCADUTO") == analyze("Perché è già SCADUTO")


@pytest.mark.offline
@pytest.mark.parametrize("spelling", ["16.01.04", "16 01 04", "160104", "16-01-04"])
def test_eer_code_gives_the_same_code_term_whatever_the_separators(spelling):
    assert "c:160104" in analyze(f"codice EER {spelling} rifiuti")[0]


@pytest.mark.offline
def test_hazardous_star_code_is_never_conflated_with_the_plain_code():
    star, plain = analyze("rifiuto 16.01.04* pericoloso")[0], analyze("rifiuto 16.01.04 non pericoloso")[0]
    assert "c:160104*" in star and "c:160104" not in star
    assert "c:160104" in plain and "c:160104*" not in plain
    assert extract_anchors("16.01.04*") == ("c:160104*",)
    assert extract_anchors("16.01.04") == ("c:160104",)


@pytest.mark.offline
def test_a_six_digit_stretch_inside_a_longer_number_is_not_a_code():
    assert not [t for t in analyze("matricola 12345678 e 2016.01.04")[0] if t.startswith("c:")]
    assert not [t for t in analyze("indirizzo 10.16.01.04.77")[0] if t.startswith("c:")]


@pytest.mark.offline
def test_statutory_reference_matches_across_spellings_of_the_number():
    assert extract_anchors("ai sensi del D.Lgs. 152/06") == ("a:lgs 152", "r:152/06")
    assert "r:152/06" in analyze("D.Lgs. 152 / 06, parte quarta")[0]
    assert "152 06" in analyze("decreto 152 06")[0]          # spelled with a space: still the same adjacent pair


@pytest.mark.offline
def test_a_year_is_not_expanded_or_guessed():
    assert "r:152/06" not in analyze("D.Lgs. 152/2006")[0]


@pytest.mark.offline
def test_article_anchor_needs_a_dot_in_the_query_but_not_in_the_text():
    assert extract_anchors("Art. 183") == ("a:art 183",)
    assert extract_anchors("art 183") == ()                   # no dot: a plain word and a number, not an identifier
    assert "a:art 183" in analyze("Art 183 del decreto")[0] and "a:art 183" in analyze("Art. 183")[0]


@pytest.mark.offline
def test_article_number_is_not_a_prefix_of_a_longer_number():
    hits = _scan("Art. 183", ["art. 1830 comma 1", "art. 183 comma 2"])
    # `1830` is another number: the chunk shares only the word "art" and holds no exact reference
    assert [(h.key, h.anchors) for h in hits] == [(("d", 1), 1), (("d", 0), 0)]


@pytest.mark.offline
def test_protocol_number_with_year_is_exact_and_not_the_bare_number():
    assert extract_anchors("prot. n. 1234/2024") == ("a:n 1234", "r:1234/2024")
    hits = _scan("protocollo 1234/2024", ["rif. 1234/2023", "rif. 1234/2024", "rif. 1234"])
    top = hits[0]
    assert top.key == ("d", 1) and top.anchors == 1
    assert all(h.anchors == 0 for h in hits[1:])


# ----------------------------------------------------------------------------- BM25
@pytest.mark.offline
def test_bm25_ranks_the_rarer_term_higher_and_is_length_normalised():
    texts = ["contratto contratto contratto", "contratto fornitura", "fornitura fornitura caldaia e altro testo lungo "
             "con molte parole che non c'entrano nulla qui dentro"]
    assert _keys(_scan("caldaia", texts)) == [2]
    hits = _scan("contratto fornitura", texts)
    assert hits[0].score >= hits[1].score >= hits[2].score
    short, long_ = _scan("fornitura", ["fornitura", "fornitura " + "parola " * 40])
    assert short.key == ("d", 0) and short.score > long_.score


@pytest.mark.offline
def test_bm25_matches_the_formula_for_a_single_term():
    hits = _scan("alfa", ["alfa beta", "gamma delta", "alfa alfa gamma"])
    n, df, avgdl, k1, b = 3, 2, (2 + 2 + 3) / 3, 1.2, 0.75
    idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
    expected = {0: idf * 1 * (k1 + 1) / (1 + k1 * (1 - b + b * 2 / avgdl)),
                2: idf * 2 * (k1 + 1) / (2 + k1 * (1 - b + b * 3 / avgdl))}
    assert {h.key[1]: h.score for h in hits} == pytest.approx(expected)


@pytest.mark.offline
def test_lexical_scorer_streamed_in_any_order_of_batches_scores_like_one_pass():
    texts = [f"voce {i} " + ("art. 183 " if i % 3 == 0 else "") + "testo " * (i % 5) for i in range(12)]
    whole = _scan("art. 183 testo", texts, 12)
    shuffled = LexicalScorer("art. 183 testo")
    for position in sorted(range(12), key=lambda p: (p * 7) % 12):
        shuffled.add(("d", position), texts[position])
    assert [(h.key, h.score, h.anchors) for h in shuffled.finish(12)] == [(h.key, h.score, h.anchors) for h in whole]


@pytest.mark.offline
def test_a_chunk_without_any_query_term_is_never_returned_and_nothing_is_guessed():
    assert _scan("caldaia", ["fattura gas", "contratto luce"]) == []
    assert _scan("???", ["fattura gas"]) == []                # a query with no term at all
    assert LexicalScorer("   caldaia ").finish(5) == []       # nothing scanned


@pytest.mark.offline
def test_ties_break_by_document_id_then_chunk_index():
    scorer = LexicalScorer("alfa")
    for key in [("d2", 0), ("d1", 3), ("d1", 1)]:
        scorer.add(key, "alfa")
    assert [h.key for h in scorer.finish(5)] == [("d1", 1), ("d1", 3), ("d2", 0)]


@pytest.mark.offline
def test_anchored_chunks_rank_before_stronger_unanchored_ones():
    hits = _scan("codice 16.01.04*", ["codice codice codice 16 01 04 codice", "elenco: 16.01.04* altro"])
    assert [(h.key[1], h.anchors) for h in hits] == [(1, 1), (0, 0)]


@pytest.mark.offline
def test_limit_cuts_the_list_and_must_be_positive():
    assert len(_scan("alfa", ["alfa"] * 5, 2)) == 2
    with pytest.raises(ValueError):
        _scan("alfa", ["alfa"], 0)


@pytest.mark.offline
@pytest.mark.parametrize("query", ["", "   ", "\n"])
def test_a_blank_query_is_refused(query):
    with pytest.raises(ValueError):
        LexicalScorer(query)


# ----------------------------------------------------------------------------- RRF and fusion
@pytest.mark.offline
def test_rrf_scores_match_the_formula_and_sum_across_lists():
    fused = dict(reciprocal_rank_fusion([[("a", 0), ("b", 0)], [("b", 0), ("c", 0)]], k=60))
    assert fused[("a", 0)] == pytest.approx(1 / 61)
    assert fused[("b", 0)] == pytest.approx(1 / 62 + 1 / 61)
    assert fused[("c", 0)] == pytest.approx(1 / 62)
    assert [k for k, _ in reciprocal_rank_fusion([[("a", 0), ("b", 0)], [("b", 0), ("c", 0)]], k=60)][0] == ("b", 0)


@pytest.mark.offline
def test_rrf_counts_a_repeated_key_of_one_list_once_and_breaks_ties_by_key():
    assert reciprocal_rank_fusion([[("b", 0), ("b", 0)]], k=1) == [(("b", 0), 0.5)]
    tie = reciprocal_rank_fusion([[("b", 0)], [("a", 0)]], k=60)
    assert [key for key, _ in tie] == [("a", 0), ("b", 0)]


@pytest.mark.offline
@pytest.mark.parametrize("k", [0, -1, True, 1.5])
def test_rrf_refuses_a_bad_k(k):
    with pytest.raises(ValueError):
        reciprocal_rank_fusion([[("a", 0)]], k=k)


@pytest.mark.offline
def test_fusion_with_no_lexical_hit_reproduces_the_dense_order_exactly():
    dense = [("d", 4), ("d", 1), ("d", 9), ("d", 2), ("d", 7)]
    assert fuse(dense, [], 3) == dense[:3]
    assert fuse(dense, [], 10) == dense


@pytest.mark.offline
def test_fusion_never_returns_a_key_outside_the_candidate_lists():
    dense = [("d", 1), ("d", 2)]
    lexical = [LexicalHit(("d", 3), 2.0, 0), LexicalHit(("d", 1), 1.0, 0)]
    assert set(fuse(dense, lexical, 10)) == {("d", 1), ("d", 2), ("d", 3)}


@pytest.mark.offline
def test_fusion_rewards_a_chunk_both_lists_agree_on():
    dense = [("d", 1), ("d", 2), ("d", 3)]
    lexical = [LexicalHit(("d", 3), 2.0, 0), LexicalHit(("d", 2), 1.0, 0)]
    assert fuse(dense, lexical, 3)[0] in {("d", 2), ("d", 3)}


@pytest.mark.offline
def test_anchor_floor_keeps_the_best_anchored_chunks_inside_top_k():
    dense = [("d", i) for i in range(10)]                                   # the exact chunks are far down the dense list
    lexical = [LexicalHit(("x", 1), 9.0, 1), LexicalHit(("x", 2), 8.0, 1), LexicalHit(("x", 3), 7.0, 1)]
    out = fuse(dense, lexical, 4)
    assert out == [("d", 0), ("x", 1), ("d", 1), ("x", 2)]                  # floor = max(1, 4 // 2) = 2, rest by fused order
    assert ("x", 3) not in out                                              # a third exact chunk does not push dense out


@pytest.mark.offline
def test_anchor_floor_is_at_least_one_slot_even_for_top_k_one():
    dense = [("d", 0), ("d", 1)]
    assert fuse(dense, [LexicalHit(("x", 0), 1.0, 1)], 1) == [("x", 0)]


@pytest.mark.offline
@pytest.mark.parametrize("anchors, kept", [(1, True), (0, False)])
def test_only_an_exact_identifier_earns_a_reserved_slot(anchors, kept):
    dense = [("d", i) for i in range(6)]
    lexical = [LexicalHit(("x", i), 9.0 - i, anchors if i == 4 else 0) for i in range(5)]   # the target is lexical rank 5
    assert (("x", 4) in fuse(dense, lexical, 2)) is kept


@pytest.mark.offline
def test_fuse_refuses_a_non_positive_top_k():
    with pytest.raises(ValueError):
        fuse([("d", 0)], [], 0)


@pytest.mark.offline
def test_candidate_pool_is_never_below_twice_top_k_and_never_above_the_cap():
    assert hybrid.candidate_pool(4, 20) == 20 and hybrid.candidate_pool(40, 20) == 80
    assert hybrid.candidate_pool(600, 20) == hybrid.MAX_POOL == 1000                # a search never asks for more
    with pytest.raises(ValueError):
        hybrid.candidate_pool(0, 20)


# ----------------------------------------------------------------------------- cosine distance
@pytest.mark.offline
def test_cosine_distance_is_one_minus_the_cosine_and_refuses_a_zero_vector():
    assert cosine_distance([1.0, 0.0], [1.0, 0.0]) == pytest.approx(0.0)
    assert cosine_distance([1.0, 0.0], [0.0, 1.0]) == pytest.approx(1.0)
    assert cosine_distance([1.0, 0.0], [-1.0, 0.0]) == pytest.approx(2.0)
    with pytest.raises(ValueError):
        cosine_distance([0.0, 0.0], [1.0, 0.0])
    with pytest.raises(ValueError):
        cosine_distance([1.0], [1.0, 0.0])


# ----------------------------------------------------------------------------- layering
@pytest.mark.offline
def test_module_imports_only_the_standard_library():
    tree = ast.parse(Path(hybrid.__file__).read_text(encoding="utf-8"))
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= {"__future__", "dataclasses", "heapq", "math", "re", "typing", "unicodedata", "collections"}
