"""Merging of retrieved chunks into passages, and packing of passages into context pages (ADR 0015).

Pure and deterministic: stdlib only, no model, no clock. The merge trusts exactly two facts a chunk carries, its
`document_id` and its `chunk_index` (the position among the chunks of that upload). It never infers adjacency from a file
name, a page number or the text. A chunk without both (a legacy chunk) passes through untouched.

Every page a merged passage covers stays in `Passage.pages`, so a citation is never lost by merging.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple


@dataclass(frozen=True)
class Passage:
    """One or more retrieved chunks read as a single source. `pages` are the exact pages of its chunks, in document
    order and without repeats (empty when a chunk has no integer page). `rank` is the retrieval position of its best
    chunk (0 is the best match)."""

    text: str
    pages: Tuple[int, ...]
    document_id: str
    document_name: str
    chunk_indexes: Tuple[int, ...]
    rank: int

    def as_chunk(self) -> Dict[str, Any]:
        """The chunk-like dict `build_rag_prompt` reads: the first page as `page_number`, all of them as `pages`."""
        out: Dict[str, Any] = {"text": self.text, "page_number": self.pages[0] if self.pages else "N/A",
                               "pages": list(self.pages), "document_name": self.document_name}
        if self.document_id:
            out["document_id"] = self.document_id
        return out


@dataclass(frozen=True)
class _Item:
    rank: int
    text: str
    document_id: str
    document_name: str
    page: Optional[int]
    position: Optional[int]          # chunk_index; `None` when the chunk cannot be placed


def _whole(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _item(rank: int, chunk: Mapping[str, Any]) -> _Item:
    meta = chunk.get("metadata") if isinstance(chunk.get("metadata"), dict) else {}
    document_id = chunk.get("document_id") or meta.get("document_id")
    page = chunk.get("page_number") if chunk.get("page_number") is not None else meta.get("page_number")
    name = chunk.get("document_name") or meta.get("document_name") or ""
    position = _whole(chunk["chunk_index"] if "chunk_index" in chunk else meta.get("chunk_index"))
    return _Item(rank=rank, text=str(chunk.get("text", "")).strip(), document_id=str(document_id or "").strip(),
                 document_name=str(name), page=page if isinstance(page, int) and not isinstance(page, bool) else None,
                 position=position)


def _join(previous: _Item, following: _Item, overlap: int) -> str:
    """The text `following` adds to `previous`. On the same page the chunker repeats up to `overlap` characters: they
    are removed only when the end of one chunk and the start of the next are exactly equal over at least half of it
    (the longest such stretch); anything else keeps both chunks whole. On another page nothing is repeated."""
    if previous.page is not None and previous.page == following.page and overlap > 0:
        longest = min(overlap, len(previous.text), len(following.text))
        for size in range(longest, max(1, overlap // 2) - 1, -1):
            if previous.text.endswith(following.text[:size]):
                return following.text[size:]
        return "\n" + following.text
    return "\n\n" + following.text


def _passage(members: Sequence[_Item], text: str) -> Passage:
    pages: List[int] = []
    for member in members:
        if member.page is not None and member.page not in pages:
            pages.append(member.page)
    first = members[0]
    return Passage(text=text, pages=tuple(pages), document_id=first.document_id, document_name=first.document_name,
                   chunk_indexes=tuple(m.position for m in members if m.position is not None),
                   rank=min(m.rank for m in members))


def merge_chunks(chunks: Sequence[Mapping[str, Any]], *, max_chars: int, overlap: int) -> List[Passage]:
    """Passages of `chunks`, best rank first. Chunks of one `document_id` with consecutive `chunk_index` values are
    joined in document order, a passage stopping before it would pass `max_chars` (a single chunk is never cut).
    The same chunk retrieved twice counts once. `overlap` is the chunker's `RAG_CHUNK_OVERLAP`. The overlap removal
    assumes ordinary text: in a text made of one repeated pattern an equal stretch is not proof of an overlap."""
    if max_chars < 1:
        raise ValueError("max_chars must be at least 1")
    items = [_item(rank, chunk) for rank, chunk in enumerate(chunks)]
    placed: Dict[str, Dict[int, _Item]] = {}
    out: List[Passage] = []
    for item in items:
        if item.document_id and item.position is not None:
            placed.setdefault(item.document_id, {}).setdefault(item.position, item)       # the best rank of a repeat wins
        else:
            out.append(_passage([item], item.text))
    for document_id, by_position in placed.items():
        run: List[_Item] = []
        text = ""
        for position in sorted(by_position):
            item = by_position[position]
            if run and run[-1].position is not None and position == run[-1].position + 1:
                joined = text + _join(run[-1], item, overlap)
                if len(joined) <= max_chars:
                    run.append(item)
                    text = joined
                    continue
            if run:
                out.append(_passage(run, text))
            run, text = [item], item.text
        out.append(_passage(run, text))
    out.sort(key=lambda p: (p.rank, p.document_id, p.chunk_indexes))
    return out


def format_pages(pages: Sequence[int]) -> str:
    """Exact pages as ranges: (41, 42, 43) -> "41-43", (41, 43) -> "41, 43", () -> "N/A"."""
    if not pages:
        return "N/A"
    parts: List[str] = []
    start = previous = pages[0]
    for page in list(pages[1:]) + [None]:                      # type: ignore[list-item]
        if page is not None and page == previous + 1:
            previous = page
            continue
        parts.append(str(start) if start == previous else f"{start}-{previous}")
        if page is not None:
            start = previous = page
    return ", ".join(parts)


def pack_pages(sizes: Sequence[int], budget: int) -> List[List[int]]:
    """Positions of `sizes` grouped into consecutive pages of at most `budget` in total, in the given (rank) order. A
    source is never skipped to make a lower-ranked one fit, and one larger than the budget is alone on its page: it is
    never dropped."""
    if budget < 1:
        raise ValueError("budget must be at least 1")
    pages: List[List[int]] = []
    used = 0
    for position, size in enumerate(sizes):
        if pages and used + size <= budget:
            pages[-1].append(position)
            used += size
        else:
            pages.append([position])
            used = size
    return pages
