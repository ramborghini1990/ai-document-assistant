"""One `VectorIndex` behaviour on both backends (ADR 0008): the local Chroma index runs with the `sqlite` leg, the
`pgvector` index with the PostgreSQL legs (`TEST_DATABASE_URL`). Tenant isolation exists only on PostgreSQL and is
tested in `test_live_pgvector.py`."""
import chromadb
import pytest

from app.rag import retriever, vectorstore
from app.rag.chunker import split_text_into_chunks
from app.services import adapters
from app.services.adapters import ChromaVectorIndex, PgVectorIndex
from app.storage.pg_vectors import PostgresChunkStore

EXACT = "elenco 16.01.04* batterie al piombo"
VECTORS = {"domanda": [1.0, 0.0, 0.0], "vicino": [2.0, 0.0, 0.0], "medio": [1.0, 1.0, 0.0],
           "lontano": [0.0, 0.0, 1.0], "codice 16.01.04*": [1.0, 0.0, 0.0], EXACT: [0.0, 0.0, 1.0]}


class LookupEmbedder:
    def embed(self, texts):
        return [list(VECTORS[t]) for t in texts]


def _wipe(client):
    for collection in client.list_collections():
        client.delete_collection(getattr(collection, "name", collection))


@pytest.fixture
def index(backend, monkeypatch):
    if backend.name == "sqlite":
        client = chromadb.EphemeralClient()
        _wipe(client)
        monkeypatch.setattr(vectorstore, "get_chroma_client", lambda: client)
        monkeypatch.setattr(retriever, "get_batch_embeddings", LookupEmbedder().embed)
        yield ChromaVectorIndex()
        _wipe(client)
    else:
        yield PgVectorIndex(PostgresChunkStore(), LookupEmbedder(), "modello-di-prova")


@pytest.fixture
def add(backend, index):
    """`add(*texts)` registers a document named `fattura.pdf` with one page per text and indexes it."""
    user = backend.user("a")

    def _add(*texts):
        document = backend.repos.documents.add(user, "fattura.pdf", tenant_id="a").document_id
        pages = [{"page_number": n, "text": text} for n, text in enumerate(texts, 1)]
        chunks = split_text_into_chunks(pages, "fattura.pdf", document_id=document)
        assert index.add_chunks(chunks, LookupEmbedder().embed(texts), tenant_id="a") == len(texts)
        return document

    return _add


@pytest.mark.offline
def test_add_and_count_are_per_upload_id_for_the_same_file_name(index, add):
    first, second = add("vicino"), add("medio", "lontano")
    assert (index.count_chunks(first, tenant_id="a"), index.count_chunks(second, tenant_id="a")) == (1, 2)
    assert index.count_chunks("mai-esistito", tenant_id="a") == 0


@pytest.mark.offline
def test_results_are_ordered_by_cosine_distance_and_limited_to_top_k(index, add):
    document = add("lontano", "medio", "vicino")
    found = index.retrieve("domanda", [document], 3, tenant_id="a")
    assert [c["text"] for c in found] == ["vicino", "medio", "lontano"]              # direction, not length
    assert [c["distance"] for c in found] == pytest.approx([0.0, 1 - 2 ** -0.5, 1.0], abs=1e-5)
    assert [c["text"] for c in index.retrieve("domanda", [document], 2, tenant_id="a")] == ["vicino", "medio"]


@pytest.mark.offline
def test_retrieval_never_leaves_the_given_ids(index, add):
    near, far = add("vicino"), add("lontano")
    assert [c["document_id"] for c in index.retrieve("domanda", [far], 5, tenant_id="a")] == [far]
    assert [c["document_id"] for c in index.retrieve("domanda", [near, far], 5, tenant_id="a")] == [near, far]
    assert index.retrieve("domanda", [], 5, tenant_id="a") == []
    assert index.retrieve("domanda", ["mai-esistito"], 5, tenant_id="a") == []


@pytest.mark.offline
def test_remove_deletes_only_that_upload(index, add):
    first, second = add("vicino"), add("medio")
    index.remove_document(first, tenant_id="a")
    index.remove_document(first, tenant_id="a")                                       # idempotent
    assert (index.count_chunks(first, tenant_id="a"), index.count_chunks(second, tenant_id="a")) == (0, 1)


@pytest.mark.offline
def test_both_backends_return_the_same_result_shape(index, add):
    document = add("medio")
    (found,) = index.retrieve("domanda", [document], 5, tenant_id="a")
    found.pop("distance")
    assert found == {"text": "medio", "page_number": 1, "document_name": "fattura.pdf", "document_id": document,
                     "chunk_index": 0,
                     "metadata": {"document_name": "fattura.pdf", "page_number": 1, "char_length": 5,
                                  "document_id": document, "chunk_index": 0}}


@pytest.mark.offline
def test_both_backends_return_the_position_of_each_chunk_in_its_upload(index, add):
    """The merge of adjacent chunks (ADR 0015) trusts this number: it must be the same on Chroma and on pgvector."""
    document = add("lontano", "medio", "vicino")
    found = index.retrieve("domanda", [document], 3, tenant_id="a")
    assert {c["text"]: c["chunk_index"] for c in found} == {"lontano": 0, "medio": 1, "vicino": 2}
    assert all(c["metadata"]["chunk_index"] == c["chunk_index"] for c in found)


# ----------------------------------------------------------------------------- hybrid retrieval (ADR 0017)
@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    for name in ("RAG_RETRIEVAL_MODE", "RAG_RRF_K", "RAG_HYBRID_POOL"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.offline
def test_hybrid_finds_an_exact_code_the_vector_search_ranks_last_on_both_backends(index, add):
    document = add("vicino", "medio", "lontano", EXACT)
    assert [c["text"] for c in index.retrieve("codice 16.01.04*", [document], 1, tenant_id="a")] == [EXACT]
    exact = next(c for c in index.retrieve("codice 16.01.04*", [document], 4, tenant_id="a") if c["text"] == EXACT)
    assert exact["distance"] == pytest.approx(1.0, abs=1e-5) and exact["chunk_index"] == 3       # a real distance, not a guess


@pytest.mark.offline
def test_dense_mode_still_returns_the_vector_order_on_both_backends(index, add, monkeypatch):
    document = add("vicino", "medio", "lontano", EXACT)
    monkeypatch.setenv("RAG_RETRIEVAL_MODE", "dense")
    assert [c["text"] for c in index.retrieve("codice 16.01.04*", [document], 2, tenant_id="a")] == ["vicino", "medio"]


@pytest.mark.offline
def test_hybrid_never_returns_a_document_outside_the_scope_or_chunks_that_were_removed(index, add):
    kept, removed, outside = add("vicino", EXACT), add("medio", EXACT), add(EXACT)
    index.remove_document(removed, tenant_id="a")
    found = index.retrieve("codice 16.01.04*", [kept], 5, tenant_id="a")
    assert {c["document_id"] for c in found} == {kept}                          # neither `removed` nor `outside` is in scope
    assert index.retrieve("codice 16.01.04*", [], 5, tenant_id="a") == []
    # (a live document whose chunks were removed is refused on PostgreSQL, ADR 0008: see test_live_pgvector.py)


@pytest.mark.offline
def test_hybrid_reads_every_page_of_the_scope_on_both_backends(index, add, monkeypatch):
    monkeypatch.setattr(adapters, "SCAN_PAGE_SIZE", 2)
    monkeypatch.setattr(retriever, "SCAN_PAGE_SIZE", 2)
    document = add("vicino", "medio", "lontano", "vicino", EXACT)                # five chunks, three pages of two
    assert [c["text"] for c in index.retrieve("codice 16.01.04*", [document], 1, tenant_id="a")] == [EXACT]


@pytest.mark.offline
def test_both_backends_return_the_same_hybrid_result(index, add):
    document = add("vicino", "medio", "lontano", EXACT)
    found = index.retrieve("codice 16.01.04*", [document], 2, tenant_id="a")
    assert sorted(c["text"] for c in found) == sorted(["vicino", EXACT])         # one slot reserved for the exact code
    assert all(set(c) == {"text", "metadata", "page_number", "document_name", "document_id", "chunk_index", "distance"}
               for c in found)
