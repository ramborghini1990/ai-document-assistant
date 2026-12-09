"""One `VectorIndex` behaviour on both backends (ADR 0008): the local Chroma index runs with the `sqlite` leg, the
`pgvector` index with the PostgreSQL legs (`TEST_DATABASE_URL`). Tenant isolation exists only on PostgreSQL and is
tested in `test_live_pgvector.py`."""
import chromadb
import pytest

from app.rag import retriever, vectorstore
from app.rag.chunker import split_text_into_chunks
from app.services.adapters import ChromaVectorIndex, PgVectorIndex
from app.storage.pg_vectors import PostgresChunkStore

VECTORS = {"domanda": [1.0, 0.0, 0.0], "vicino": [2.0, 0.0, 0.0], "medio": [1.0, 1.0, 0.0],
           "lontano": [0.0, 0.0, 1.0]}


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
