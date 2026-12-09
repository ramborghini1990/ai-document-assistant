"""Hybrid retrieval (ADR 0017): a deterministic lexical scorer (BM25 with identifier-aware terms), Reciprocal Rank Fusion
and the anchor floor. Pure: stdlib only, no model, no clock, no database. The callers (the vector-index adapters) stream
the text of the chunks in scope through `LexicalScorer`, run the dense search separately, and `fuse` the two rankings.

Why it exists: a dense search can rank a chunk that holds the exact code the question names (`16.01.04*`, `D.Lgs.
152/06`, `Art. 183`, a protocol number) below ten paragraphs that merely talk about waste. The lexical side cannot miss it.

What is an identifier: a *shape*, never a word list (AGENTS.md, Principle 3). Nothing here names a domain, a schema, a
document type or a language:
- a code of three groups of two digits (`16.01.04`, `16 01 04`, `160104`, `16-01-04`), the trailing `*` kept: `16.01.04*`
  (hazardous) and `16.01.04` are different codes and never match each other;
- a number and a year separated by a slash (`152/06`, `1234/2024`), written exactly: a two-digit year is never expanded
  to four (that would be a guess);
- a short abbreviation, a dot and a number (`Art. 183`, `n. 1234`, `Lgs. 152`).
Besides the words, every text yields adjacent pairs that contain a number (`art 183`, `152 06`), so a reference is matched
as a unit and `183` never matches `1830` (numbers are whole tokens).

Keys identify a chunk across the two lists: `(document_id, chunk_index)`, or `(backend id, -1)` for a legacy chunk that has
no position.
"""
from __future__ import annotations

import heapq
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

Key = Tuple[str, int]

BM25_K1 = 1.2
BM25_B = 0.75
RRF_K = 60
MAX_POOL = 1000             # most candidates a list may contribute: the most one storage search is allowed to return
SCAN_PAGE_SIZE = 500        # chunks a caller reads per request while streaming a scope through `LexicalScorer`

_TOKEN = re.compile(r"\d+\*?|[^\W\d_]+")
# three groups of two digits, not part of a longer number (`2016.01.04`, `10.16.01.04.77`, `12345678` are not codes)
_CODE = re.compile(r"(?<!\d)(?<!\d[.,/\-])(\d{2})[ .\-]?(\d{2})[ .\-]?(\d{2})(\*?)(?!\d|[.,/\-]\d)")
_REFERENCE = re.compile(r"(?<!\d)(?<!\d/)(\d{1,6})\s*/\s*(\d{2,4})(?!\d)")
# a whole short word (at most five letters), an optional dot, a number: `art. 183`, `n. 1234`
_ARTICLE = re.compile(r"(?<![^\W\d_])([^\W\d_]{1,5})(\.?)\s*(\d+)")


def _fold(text: str) -> str:
    """Case and accent folding (`Perché` = `perche`), compatibility forms unified."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _identifiers(folded: str, *, dotted_only: bool) -> List[str]:
    out = [f"c:{m.group(1)}{m.group(2)}{m.group(3)}{m.group(4)}" for m in _CODE.finditer(folded)]
    out += [f"r:{m.group(1)}/{m.group(2)}" for m in _REFERENCE.finditer(folded)]
    out += [f"a:{m.group(1)} {m.group(3)}" for m in _ARTICLE.finditer(folded) if m.group(2) or not dotted_only]
    return out


def analyze(text: str) -> Tuple["Counter[str]", int]:
    """(term frequencies, length in words) of a text. Terms are the words, the adjacent pairs that contain a number and the
    identifiers (`c:`, `r:`, `a:` prefixes: a word never contains a colon, so the kinds cannot collide)."""
    folded = _fold(text)
    tokens = _TOKEN.findall(folded)
    terms: Counter[str] = Counter(tokens)
    for left, right in zip(tokens, tokens[1:]):
        if left[0].isdigit() or right[0].isdigit():
            terms[f"{left} {right}"] += 1
    terms.update(_identifiers(folded, dotted_only=False))
    return terms, len(tokens)


def extract_anchors(query: str) -> Tuple[str, ...]:
    """The identifiers a question names, sorted and without repeats. A short word and a number count only when the question
    writes the dot (`Art. 183`): `il 15` or `art 183` are ordinary words, not an exact reference, though they still score."""
    return tuple(sorted(set(_identifiers(_fold(query), dotted_only=True))))


@dataclass(frozen=True)
class LexicalHit:
    """A chunk that shares at least one term with the question. `anchors` is how many of the question's identifiers the chunk
    holds exactly."""

    key: Key
    score: float
    anchors: int


class LexicalScorer:
    """BM25 over a stream of chunks, fixed to one question. Feed every chunk of the scope once with `add` (the statistics
    `N`, document frequency and average length are those of that scope), then call `finish`. Only the term counts of the
    chunks that match are kept, never their text, so memory follows the matches and not the scope. The result does not
    depend on the order the chunks were added in."""

    def __init__(self, query: str, *, k1: float = BM25_K1, b: float = BM25_B) -> None:
        if not isinstance(query, str) or not query.strip():
            raise ValueError("Retrieval query cannot be empty.")
        terms, _ = analyze(query)
        self._terms = tuple(sorted(terms))
        self._wanted = frozenset(terms)
        self.anchors = extract_anchors(query)
        self._k1, self._b = k1, b
        self._chunks = 0
        self._words = 0
        self._df: Counter[str] = Counter()
        self._matches: Dict[Key, Tuple[int, Dict[str, int]]] = {}

    def add(self, key: Key, text: str) -> None:
        counts, length = analyze(text)
        self._chunks += 1
        self._words += length
        if not self._wanted:
            return
        found = {term: counts[term] for term in self._wanted if term in counts}
        if found:
            self._df.update(found.keys())
            self._matches[key] = (length, found)

    def finish(self, limit: int) -> List[LexicalHit]:
        """The best `limit` chunks: more exact identifiers first, then BM25, then the key (a fixed order for equal scores)."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a whole number of at least 1")
        if not self._matches:
            return []
        average = self._words / self._chunks if self._words else 1.0
        idf = {term: math.log(1 + (self._chunks - df + 0.5) / (df + 0.5)) for term, df in self._df.items()}
        anchors = frozenset(self.anchors)
        hits = []
        for key, (length, found) in self._matches.items():
            score = 0.0
            for term in self._terms:                        # sorted: the same sum order for the same chunk, always
                count = found.get(term)
                if count:
                    score += idf[term] * count * (self._k1 + 1) / (
                        count + self._k1 * (1 - self._b + self._b * length / average))
            hits.append(LexicalHit(key, score, sum(1 for term in found if term in anchors)))
        return heapq.nsmallest(limit, hits, key=lambda h: (-h.anchors, -h.score, h.key))


def _positive_whole(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a whole number of at least 1")
    return value


def reciprocal_rank_fusion(rankings: Sequence[Sequence[Key]], *, k: int = RRF_K) -> List[Tuple[Key, float]]:
    """`sum(1 / (k + rank))` over the lists a key appears in (rank from 1; a key repeated inside one list counts once, at its
    first place), best first, equal scores by key."""
    _positive_whole("k", k)
    scores: Dict[Key, float] = {}
    for ranking in rankings:
        seen = set()
        for rank, key in enumerate(ranking, start=1):
            if key in seen:
                continue
            seen.add(key)
            scores[key] = scores.get(key, 0.0) + 1.0 / (k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def candidate_pool(top_k: int, minimum: int) -> int:
    """How many candidates each list contributes: at least `minimum`, never fewer than twice what is returned, and never more
    than `MAX_POOL`."""
    return min(MAX_POOL, max(_positive_whole("minimum", minimum), 2 * _positive_whole("top_k", top_k)))


def fuse(dense: Sequence[Key], lexical: Sequence[LexicalHit], top_k: int, *, k: int = RRF_K) -> List[Key]:
    """The `top_k` keys of the two rankings fused, best first. Anchor floor: the best `max(1, top_k // 2)` chunks that hold an
    exact identifier of the question are always kept, whatever the dense search thought of them; the other places go to
    the fused order. Only keys of the two lists are ever returned. With no lexical hit the dense order is returned as it is."""
    _positive_whole("top_k", top_k)
    order = [key for key, _ in reciprocal_rank_fusion([list(dense), [hit.key for hit in lexical]], k=k)]
    reserved = list(dict.fromkeys(hit.key for hit in lexical if hit.anchors > 0))[:max(1, top_k // 2)]
    chosen = set(reserved)
    for key in order:
        if len(chosen) >= top_k:
            break
        chosen.add(key)
    return [key for key in order if key in chosen]


def cosine_distance(left: Sequence[float], right: Sequence[float]) -> float:
    """`1 - cosine similarity`, the distance Chroma's cosine space and pgvector's `<=>` report."""
    if len(left) != len(right):
        raise ValueError("vectors must have the same dimension")
    norm_left = math.sqrt(math.fsum(x * x for x in left))
    norm_right = math.sqrt(math.fsum(x * x for x in right))
    if norm_left == 0.0 or norm_right == 0.0:
        raise ValueError("cosine distance is undefined for a zero vector")
    return 1.0 - math.fsum(x * y for x, y in zip(left, right)) / (norm_left * norm_right)
