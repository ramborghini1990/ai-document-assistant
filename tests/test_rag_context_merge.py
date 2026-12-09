"""Merging of retrieved chunks into passages, and packing of passages into context pages (ADR 0015). Pure: the
merge uses only `document_id` + `chunk_index`; it never guesses from a file name, a page or the text."""
import subprocess
import sys

import pytest

from app.rag.context_merge import Passage, format_pages, merge_chunks, pack_pages

OVERLAP = 200


def _chunk(doc, index, page, text=None, name="manuale.pdf", **extra):
    return {"text": text if text is not None else f"testo-{doc}-{index}", "document_id": doc, "chunk_index": index,
            "page_number": page, "document_name": name, **extra}


def _merge(chunks, max_chars=10_000, overlap=OVERLAP):
    return merge_chunks(chunks, max_chars=max_chars, overlap=overlap)


def _citations(passages):
    return {(p.document_id, page) for p in passages for page in p.pages}


@pytest.mark.offline
def test_consecutive_chunks_of_one_document_become_one_passage_in_document_order():
    (passage,) = _merge([_chunk("a", 4, 2), _chunk("a", 3, 2), _chunk("a", 5, 3)])
    assert passage.chunk_indexes == (3, 4, 5) and passage.pages == (2, 3) and passage.document_id == "a"
    assert [part in passage.text for part in ("testo-a-3", "testo-a-4", "testo-a-5")] == [True] * 3
    assert passage.text.index("testo-a-3") < passage.text.index("testo-a-4") < passage.text.index("testo-a-5")


@pytest.mark.offline
def test_a_gap_in_the_positions_keeps_the_passages_apart():
    passages = _merge([_chunk("a", 1, 1), _chunk("a", 3, 1)])
    assert [p.chunk_indexes for p in passages] == [(1,), (3,)]


@pytest.mark.offline
def test_chunks_without_a_document_id_or_a_position_are_never_merged():
    legacy = [{"text": "uno", "page_number": 1, "document_name": "m.pdf"},
              {"text": "due", "page_number": 2, "document_name": "m.pdf"},
              {"text": "tre", "page_number": 3, "document_name": "m.pdf", "document_id": "a"},          # no position
              {"text": "quattro", "page_number": 4, "document_name": "m.pdf", "chunk_index": 0}]        # no identity
    passages = _merge(legacy)
    assert [p.text for p in passages] == ["uno", "due", "tre", "quattro"]
    assert all(len(p.pages) == 1 for p in passages)


@pytest.mark.offline
def test_the_same_file_name_with_different_document_ids_never_merges():
    passages = _merge([_chunk("a", 0, 1, name="fattura.pdf"), _chunk("b", 1, 1, name="fattura.pdf")])
    assert [p.document_id for p in passages] == ["a", "b"]


@pytest.mark.offline
def test_the_position_in_the_metadata_counts_when_the_root_has_none():
    chunk = {"text": "x", "metadata": {"document_id": "a", "chunk_index": 2, "page_number": 5, "document_name": "m.pdf"}}
    (passage,) = _merge([chunk])
    assert passage.document_id == "a" and passage.chunk_indexes == (2,) and passage.pages == (5,)


@pytest.mark.offline
@pytest.mark.parametrize("bad", [True, -1, "2", 1.0])
def test_a_position_that_is_not_a_whole_number_from_zero_is_ignored_not_trusted(bad):
    passages = _merge([_chunk("a", bad, 1), _chunk("a", 0, 1)])
    assert len(passages) == 2


@pytest.mark.offline
def test_an_exact_overlap_on_one_page_is_removed_once():
    shared = "q" * 134 + "FINE-COMUNE-0123456789" * 3                    # exactly the 200 characters the chunker repeats
    assert len(shared) == OVERLAP
    first, second = "inizio " + shared, shared + " seguito"
    (passage,) = _merge([_chunk("a", 0, 1, first), _chunk("a", 1, 1, second)])
    assert passage.text == "inizio " + shared + " seguito"


@pytest.mark.offline
def test_a_boundary_that_is_not_an_exact_overlap_keeps_both_chunks_whole():
    first, second = ("alfa " * 60).strip(), ("beta " * 60).strip()
    (passage,) = _merge([_chunk("a", 0, 1, first), _chunk("a", 1, 1, second)])
    assert first in passage.text and second in passage.text and len(passage.text) >= len(first) + len(second)


@pytest.mark.offline
def test_a_short_coincidence_is_not_taken_for_the_overlap():
    first, second = "x" * 300 + "ab", "ab" + "y" * 300           # 2 characters in common, far below half the overlap
    (passage,) = _merge([_chunk("a", 0, 1, first), _chunk("a", 1, 1, second)])
    assert first in passage.text and second in passage.text


@pytest.mark.offline
def test_chunks_of_different_pages_are_joined_whole_and_both_pages_are_cited():
    (passage,) = _merge([_chunk("a", 0, 41, "fine pagina"), _chunk("a", 1, 42, "inizio successiva"),
                         _chunk("a", 2, 43, "ancora")])
    assert passage.pages == (41, 42, 43)
    assert passage.text == "fine pagina\n\ninizio successiva\n\nancora"


@pytest.mark.offline
def test_the_same_chunk_retrieved_twice_counts_once():
    passages = _merge([_chunk("a", 1, 1), _chunk("a", 1, 1), _chunk("a", 2, 1)])
    assert len(passages) == 1 and passages[0].chunk_indexes == (1, 2)


@pytest.mark.offline
def test_a_passage_never_grows_past_the_cap_and_the_rest_starts_a_new_one():
    chunks = [_chunk("a", i, 1, "x" * 400) for i in range(5)]
    passages = _merge(chunks, max_chars=1000)
    assert all(len(p.text) <= 1000 for p in passages)
    assert [i for p in passages for i in p.chunk_indexes] == [0, 1, 2, 3, 4]


@pytest.mark.offline
def test_passages_follow_the_retrieval_rank_of_their_best_member():
    chunks = [_chunk("b", 9, 1), _chunk("a", 1, 1), _chunk("a", 7, 1), _chunk("a", 2, 1)]
    passages = _merge(chunks)
    assert [(p.document_id, p.chunk_indexes) for p in passages] == [("b", (9,)), ("a", (1, 2)), ("a", (7,))]
    assert [p.rank for p in passages] == [0, 1, 2]


@pytest.mark.offline
def test_every_citation_survives_the_merge():
    chunks = [_chunk("a", i, 10 + i // 2) for i in range(9)] + [_chunk("b", 4, 77), _chunk("b", 9, 80)]
    before = {(c["document_id"], c["page_number"]) for c in chunks}
    assert _citations(_merge(chunks)) == before
    assert _citations(_merge(chunks, max_chars=30)) == before        # also when the cap splits the passages


@pytest.mark.offline
def test_the_result_does_not_depend_on_anything_but_the_input():
    chunks = [_chunk("a", i, 1 + i // 3) for i in range(30)]
    assert _merge(chunks) == _merge(list(chunks))


@pytest.mark.offline
def test_an_unknown_page_is_not_invented():
    (passage,) = _merge([{"text": "x", "document_id": "a", "chunk_index": 0, "page_number": "N/A"}])
    assert passage.pages == () and format_pages(passage.pages) == "N/A"


@pytest.mark.offline
@pytest.mark.parametrize("pages, shown", [((41,), "41"), ((41, 42, 43), "41-43"), ((41, 43), "41, 43"),
                                            ((3, 4, 9, 10, 11, 20), "3-4, 9-11, 20"), ((), "N/A")])
def test_pages_are_shown_as_exact_ranges(pages, shown):
    assert format_pages(pages) == shown


@pytest.mark.offline
def test_passage_as_chunk_keeps_what_the_prompt_reads():
    passage = Passage(text="t", pages=(4, 5), document_id="a", document_name="m.pdf", chunk_indexes=(1, 2), rank=0)
    assert passage.as_chunk() == {"text": "t", "page_number": 4, "pages": [4, 5], "document_name": "m.pdf",
                                  "document_id": "a"}


# ----------------------------------------------------------------------------- packing into context pages
@pytest.mark.offline
def test_pages_are_a_stable_partition_in_rank_order_within_the_budget():
    sizes = [400, 300, 500, 200, 900, 100, 350]
    pages = pack_pages(sizes, 1000)
    assert [i for page in pages for i in page] == list(range(len(sizes)))
    assert all(sum(sizes[i] for i in page) <= 1000 for page in pages)
    assert pages == pack_pages(list(sizes), 1000) == [[0, 1], [2, 3], [4, 5], [6]]


@pytest.mark.offline
def test_packing_never_skips_a_source_to_fit_a_lower_ranked_one():
    assert pack_pages([600, 600, 100], 1000) == [[0], [1, 2]]


@pytest.mark.offline
def test_one_source_over_the_budget_is_alone_on_its_page_not_dropped():
    assert pack_pages([100, 5000, 100], 1000) == [[0], [1], [2]]


@pytest.mark.offline
def test_nothing_to_pack_gives_no_pages_and_a_bad_budget_raises():
    assert pack_pages([], 1000) == []
    with pytest.raises(ValueError, match="budget"):
        pack_pages([1], 0)


@pytest.mark.offline
def test_importing_the_merge_never_loads_a_model_sdk_and_the_package_import_cycle_is_safe():
    code = ("import sys, app.rag.context_merge, app.ai.prompts; "
            "print(sorted(n for n in ('google.genai', 'chromadb') if n in sys.modules))")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    assert out.stdout.strip() == "[]"


@pytest.mark.offline
def test_the_legacy_reexport_of_the_structured_context_builder_still_resolves():
    code = ("from app.rag import build_document_structured_context as old; "
            "from app.ai.prompts import build_document_structured_context as new; print(old is new)")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         cwd=str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    assert out.stdout.strip() == "True"
