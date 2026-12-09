"""Hybrid retrieval on the Chroma path (ADR 0017): `retrieve_relevant_chunks` and `ChromaVectorIndex` on an in-memory
Chroma client, with hand-made vectors so that the dense order is known and the exact chunk is deliberately far from it."""
import chromadb
import pytest

from app.rag import retriever, vectorstore
from app.rag.chunker import split_text_into_chunks
from app.services.adapters import ChromaVectorIndex

QUERY_VECTOR = [1.0, 0.0, 0.0]
FAR = [0.0, 0.0, 1.0]
KEYS = {"text", "metadata", "page_number", "document_name", "document_id", "chunk_index", "distance"}
CODE_QUERY = "codice 16.01.04*"
DISTRACTORS = [f"paragrafo generico sui rifiuti numero {n}" for n in range(6)]


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    for name in ("RAG_RETRIEVAL_MODE", "RAG_RRF_K", "RAG_HYBRID_POOL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def client(monkeypatch):
    client = chromadb.EphemeralClient()
    for collection in client.list_collections():
        client.delete_collection(getattr(collection, "name", collection))
    monkeypatch.setattr(vectorstore, "get_chroma_client", lambda: client)
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: [list(QUERY_VECTOR) for _ in texts])
    yield client
    for collection in client.list_collections():
        client.delete_collection(getattr(collection, "name", collection))


@pytest.fixture
def index(client):
    return ChromaVectorIndex()


def _near(n):
    return [1.0, 0.01 * (n + 1), 0.0]                       # distractors lie close to the question, in a fixed order


def _add(index, document_id, texts, vectors, name="registro.pdf"):
    pages = [{"page_number": n, "text": text} for n, text in enumerate(texts, 1)]
    chunks = split_text_into_chunks(pages, name, document_id=document_id)
    assert len(chunks) == len(texts)
    index.add_chunks(chunks, vectors)


def _registry(index, document_id="doc-a", target="elenco dei rifiuti: 16.01.04* batterie al piombo"):
    _add(index, document_id, DISTRACTORS + [target], [_near(n) for n in range(6)] + [FAR])


@pytest.mark.offline
def test_exact_code_chunk_is_found_even_when_the_dense_order_misses_it(index):
    _registry(index)
    dense = retriever.retrieve_relevant_chunks(CODE_QUERY, top_k=2, document_ids=["doc-a"], mode="dense")
    hybrid = index.retrieve(CODE_QUERY, ["doc-a"], 2)
    assert not any("16.01.04*" in c["text"] for c in dense)           # the dense search alone misses it
    assert any("16.01.04*" in c["text"] for c in hybrid) and len(hybrid) == 2


@pytest.mark.offline
def test_the_plain_code_chunk_is_not_taken_for_the_hazardous_one(index):
    plain, star = "voce 16.01.04 non pericolosa", "voce 16.01.04* pericolosa"
    _add(index, "doc-a", DISTRACTORS + [plain, star], [_near(n) for n in range(6)] + [FAR, FAR])
    # one reserved slot goes to the exact code only: the plain code shares words with the question, but is not the code
    assert [c["text"] for c in index.retrieve(CODE_QUERY, ["doc-a"], 1)] == [star]
    both = [c["text"] for c in index.retrieve(CODE_QUERY, ["doc-a"], 8)]
    assert both.index(star) < both.index(plain)


@pytest.mark.offline
def test_dense_mode_is_the_old_behaviour_by_argument_and_by_setting(index, monkeypatch):
    _registry(index)
    expected = [f"paragrafo generico sui rifiuti numero {n}" for n in range(2)]
    explicit = retriever.retrieve_relevant_chunks(CODE_QUERY, top_k=2, document_ids=["doc-a"], mode="dense")
    assert [c["text"] for c in explicit] == expected
    monkeypatch.setenv("RAG_RETRIEVAL_MODE", "dense")
    assert [c["text"] for c in index.retrieve(CODE_QUERY, ["doc-a"], 2)] == expected
    assert [c["text"] for c in retriever.retrieve_relevant_chunks(CODE_QUERY, top_k=2, document_ids=["doc-a"])] == expected


@pytest.mark.offline
def test_a_result_has_the_same_keys_as_before(index):
    _registry(index)
    found = index.retrieve(CODE_QUERY, ["doc-a"], 3)
    assert found and all(set(c) == KEYS for c in found)
    exact = next(c for c in found if "16.01.04*" in c["text"])
    assert (exact["document_id"], exact["chunk_index"], exact["page_number"], exact["document_name"]) == \
        ("doc-a", 6, 7, "registro.pdf")
    assert exact["metadata"]["chunk_index"] == 6 and exact["metadata"]["document_id"] == "doc-a"


@pytest.mark.offline
def test_a_lexical_only_hit_has_its_real_cosine_distance_not_an_invented_one(index):
    _registry(index)
    exact = next(c for c in index.retrieve(CODE_QUERY, ["doc-a"], 2) if "16.01.04*" in c["text"])
    assert exact["distance"] == pytest.approx(1.0, abs=1e-6)          # [0, 0, 1] against [1, 0, 0]


@pytest.mark.offline
def test_the_lexical_leg_never_leaves_the_given_ids(index):
    _registry(index, "doc-a", target="nessun codice qui")
    _registry(index, "doc-b")                                         # the exact chunk is in another document
    found = index.retrieve(CODE_QUERY, ["doc-a"], 3)
    assert found and {c["document_id"] for c in found} == {"doc-a"}
    assert not any("16.01.04*" in c["text"] for c in found)
    assert any("16.01.04*" in c["text"] for c in index.retrieve(CODE_QUERY, ["doc-a", "doc-b"], 3))


@pytest.mark.offline
def test_an_empty_scope_returns_nothing_without_touching_the_collection(monkeypatch):
    monkeypatch.setattr(retriever, "get_chroma_collection", lambda name: pytest.fail("the collection was opened"))
    assert retriever.retrieve_relevant_chunks(CODE_QUERY, document_ids=[]) == []


@pytest.mark.offline
def test_a_question_with_no_lexical_match_keeps_the_dense_order_exactly(index):
    _registry(index)
    hybrid = index.retrieve("quanto pesa lo scarto", ["doc-a"], 4)
    dense = retriever.retrieve_relevant_chunks("quanto pesa lo scarto", top_k=4, document_ids=["doc-a"], mode="dense")
    assert [c["text"] for c in hybrid] == [c["text"] for c in dense]
    assert [c["distance"] for c in hybrid] == [c["distance"] for c in dense]


@pytest.mark.offline
def test_at_most_top_k_chunks_come_back(index):
    _registry(index)
    for top_k in (1, 2, 5, 20):
        assert len(index.retrieve(CODE_QUERY, ["doc-a"], top_k)) == min(top_k, 7)


@pytest.mark.offline
def test_the_scan_reads_every_page_of_the_scope(index, monkeypatch):
    _registry(index)
    monkeypatch.setattr(retriever, "SCAN_PAGE_SIZE", 2)               # 7 chunks: four pages, the exact one on the last
    assert any("16.01.04*" in c["text"] for c in index.retrieve(CODE_QUERY, ["doc-a"], 2))


@pytest.mark.offline
def test_a_legacy_chunk_without_an_upload_id_is_found_by_name_and_gets_no_invented_identity(client):
    legacy = split_text_into_chunks([{"page_number": 1, "text": "vecchio elenco 16.01.04* batterie"}], "vecchio.pdf")
    vectorstore.store_chunks_in_chromadb(legacy, [list(FAR)])
    others = split_text_into_chunks([{"page_number": n, "text": t} for n, t in enumerate(DISTRACTORS, 1)], "vecchio.pdf")
    vectorstore.store_chunks_in_chromadb(others, [_near(n) for n in range(6)])
    found = retriever.retrieve_relevant_chunks(CODE_QUERY, top_k=2, document_names=["vecchio.pdf"])
    exact = next(c for c in found if "16.01.04*" in c["text"])
    assert "document_id" not in exact and "chunk_index" not in exact and set(exact) <= KEYS


@pytest.mark.offline
def test_a_failing_lexical_leg_raises_and_never_falls_back_to_the_dense_result(client, monkeypatch):
    class Collection:
        def count(self):
            return 3

        def query(self, **kwargs):
            return {"ids": [["a"]], "documents": [["testo"]], "metadatas": [[{"document_id": "d", "chunk_index": 0}]],
                    "distances": [[0.1]]}

        def get(self, **kwargs):
            raise RuntimeError("chroma get exploded")

    monkeypatch.setattr(retriever, "get_chroma_collection", lambda name: Collection())
    with pytest.raises(RuntimeError, match="chroma get exploded"):
        retriever.retrieve_relevant_chunks(CODE_QUERY, document_ids=["d"])
    assert [c["text"] for c in retriever.retrieve_relevant_chunks(CODE_QUERY, document_ids=["d"], mode="dense")] == ["testo"]


@pytest.mark.offline
@pytest.mark.parametrize("mode", ["", "lexical", "HYBRID ", 5])
def test_an_unknown_mode_argument_is_refused(index, mode):
    _registry(index)
    with pytest.raises(ValueError, match="mode"):
        retriever.retrieve_relevant_chunks(CODE_QUERY, document_ids=["doc-a"], mode=mode)


@pytest.mark.offline
def test_a_blank_query_is_still_refused_in_every_mode(index):
    for mode in ("hybrid", "dense", None):
        with pytest.raises(ValueError):
            retriever.retrieve_relevant_chunks("  ", document_ids=["doc-a"], mode=mode)


@pytest.mark.offline
@pytest.mark.parametrize("name, value", [("RAG_RETRIEVAL_MODE", "lexical"), ("RAG_RRF_K", "0"), ("RAG_HYBRID_POOL", "x")])
def test_an_explicit_dense_call_does_not_depend_on_a_valid_hybrid_setting(index, monkeypatch, name, value):
    _registry(index)
    monkeypatch.setenv(name, value)
    found = retriever.retrieve_relevant_chunks(CODE_QUERY, top_k=2, document_ids=["doc-a"], mode="dense")
    assert [c["text"] for c in found] == [f"paragrafo generico sui rifiuti numero {n}" for n in range(2)]
    with pytest.raises(ValueError, match=name):                          # the default (hybrid) still refuses it
        retriever.retrieve_relevant_chunks(CODE_QUERY, top_k=2, document_ids=["doc-a"])
