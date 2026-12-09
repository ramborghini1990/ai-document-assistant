"""`chunk_index`: the position of a chunk among those of its upload (ADR 0015). Stamped with the upload id only, stored
in the Chroma metadata when present, and equal to the position PostgreSQL assigns, so a merge can trust it."""
import chromadb
import pytest

from app.rag import retriever, vectorstore
from app.rag.chunker import split_text_into_chunks
from app.services.adapters import ChromaVectorIndex
from app.storage import prepare
from svc_support import VECTOR

PAGES = [{"page_number": 1, "text": "a" * 2500}, {"page_number": 2, "text": "breve"},
         {"page_number": 3, "text": "b" * 900}]


@pytest.mark.offline
def test_the_legacy_chunk_shape_is_unchanged_without_a_document_id():
    for chunk in split_text_into_chunks(PAGES, "x.pdf"):
        assert set(chunk) == {"chunk_id", "document_name", "page_number", "text", "char_length"}


@pytest.mark.offline
def test_chunk_index_is_stamped_in_document_order_only_with_a_document_id():
    chunks = split_text_into_chunks(PAGES, "x.pdf", document_id="doc-a")
    assert [c["chunk_index"] for c in chunks] == list(range(len(chunks)))
    assert [c["page_number"] for c in chunks] == sorted(c["page_number"] for c in chunks)
    assert all(c["document_id"] == "doc-a" for c in chunks)


@pytest.mark.offline
def test_chunk_index_is_the_position_postgres_stores():
    chunks = split_text_into_chunks(PAGES, "x.pdf", document_id="doc-a") + \
        split_text_into_chunks(PAGES, "y.pdf", document_id="doc-b")
    _, rows = prepare.chunks(chunks, [VECTOR for _ in chunks])
    assert [row[1] for row in rows] == [c["chunk_index"] for c in chunks]


@pytest.fixture
def client(monkeypatch):
    client = chromadb.EphemeralClient()
    for collection in client.list_collections():
        client.delete_collection(getattr(collection, "name", collection))
    monkeypatch.setattr(vectorstore, "get_chroma_client", lambda: client)
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: [VECTOR for _ in texts])
    yield client
    for collection in client.list_collections():
        client.delete_collection(getattr(collection, "name", collection))


@pytest.mark.offline
def test_chroma_keeps_chunk_index_when_present_and_adds_nothing_when_absent(client):
    stamped = split_text_into_chunks([{"page_number": 1, "text": "uno"}], "x.pdf", document_id="doc-a")
    legacy = split_text_into_chunks([{"page_number": 1, "text": "due"}], "x.pdf")
    index = ChromaVectorIndex()
    index.add_chunks(stamped, [VECTOR])
    vectorstore.store_chunks_in_chromadb(legacy, [VECTOR])
    metadata = {m["document_name"] + str(m.get("chunk_index")): m
                for m in client.get_collection("document_chunks").get(include=["metadatas"])["metadatas"]}
    assert metadata["x.pdf0"]["chunk_index"] == 0 and "x.pdfNone" in metadata and "chunk_index" not in metadata["x.pdfNone"]


@pytest.mark.offline
def test_a_retrieved_chunk_exposes_chunk_index_only_when_it_was_stored(client):
    index = ChromaVectorIndex()
    index.add_chunks(split_text_into_chunks([{"page_number": 1, "text": "uno"}], "x.pdf", document_id="doc-a"), [VECTOR])
    (found,) = index.retrieve("q", ["doc-a"], 5)
    assert found["chunk_index"] == 0 and found["metadata"]["chunk_index"] == 0
    vectorstore.store_chunks_in_chromadb(
        [{"chunk_id": "old", "document_name": "o.pdf", "page_number": 1, "text": "vecchio", "document_id": "doc-b"}],
        [VECTOR])
    (old,) = index.retrieve("q", ["doc-b"], 5)
    assert "chunk_index" not in old and "chunk_index" not in old["metadata"]


@pytest.mark.offline
@pytest.mark.parametrize("bad", [-1, "3", 1.5, True])
def test_a_chunk_index_that_is_not_a_position_is_refused_not_stored(client, bad):
    chunk = {"chunk_id": "c", "document_name": "x.pdf", "page_number": 1, "text": "uno", "document_id": "doc-a",
             "chunk_index": bad}
    with pytest.raises(ValueError, match="chunk_index"):
        vectorstore.store_chunks_in_chromadb([chunk], [VECTOR])
    assert client.get_or_create_collection("document_chunks").count() == 0


@pytest.mark.offline
def test_the_postgres_adapter_exposes_the_stored_position():
    from app.services.adapters import _as_chunk
    from app.storage.protocols import ChunkMatch
    match = ChunkMatch(document_id="doc-a", filename="x.pdf", page_number=4, chunk_index=7, text="testo", distance=0.1)
    found = _as_chunk(match)
    assert found["chunk_index"] == 7 and found["metadata"]["chunk_index"] == 7 and found["page_number"] == 4
