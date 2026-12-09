"""`ChromaVectorIndex` on an in-memory Chroma client: the adapter the services reach the shared index through."""
import chromadb
import pytest

from app.rag import retriever, vectorstore
from app.rag.chunker import split_text_into_chunks
from app.services.adapters import ChromaVectorIndex
from svc_support import VECTOR


def _wipe(client):
    for collection in client.list_collections():
        client.delete_collection(getattr(collection, "name", collection))


@pytest.fixture
def index(monkeypatch):
    client = chromadb.EphemeralClient()
    _wipe(client)
    monkeypatch.setattr(vectorstore, "get_chroma_client", lambda: client)
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: [VECTOR for _ in texts])
    yield ChromaVectorIndex()
    _wipe(client)


def _add(index, document_id, text, name="fattura.pdf"):
    chunks = split_text_into_chunks([{"page_number": 1, "text": text}], name, document_id=document_id)
    return index.add_chunks(chunks, [VECTOR for _ in chunks])


@pytest.mark.offline
def test_add_and_count_are_per_upload_id_even_for_the_same_file_name(index):
    assert _add(index, "doc-a", "contenuto di A") == 1 and _add(index, "doc-b", "contenuto di B") == 1
    assert (index.count_chunks("doc-a"), index.count_chunks("doc-b"), index.count_chunks("doc-x")) == (1, 1, 0)


@pytest.mark.offline
def test_retrieval_is_scoped_to_the_given_ids_and_an_empty_scope_returns_nothing(index):
    _add(index, "doc-a", "contenuto di A")
    _add(index, "doc-b", "contenuto di B")
    assert [c["text"] for c in index.retrieve("importo", ["doc-b"], 5)] == ["contenuto di B"]
    assert sorted(c["text"] for c in index.retrieve("importo", ["doc-a", "doc-b"], 5)) == \
        ["contenuto di A", "contenuto di B"]
    assert index.retrieve("importo", [], 5) == []


@pytest.mark.offline
def test_remove_deletes_only_that_upload_by_id(index):
    _add(index, "doc-a", "contenuto di A")
    _add(index, "doc-b", "contenuto di B")
    index.remove_document("doc-a")
    assert (index.count_chunks("doc-a"), index.count_chunks("doc-b")) == (0, 1)
    assert [c["text"] for c in index.retrieve("importo", ["doc-a", "doc-b"], 5)] == ["contenuto di B"]


@pytest.mark.offline
def test_a_retrieved_chunk_carries_text_page_name_id_and_distance(index):
    _add(index, "doc-a", "contenuto di A")
    (found,) = index.retrieve("importo", ["doc-a"], 5)
    assert set(found) == {"text", "metadata", "page_number", "document_name", "document_id", "chunk_index", "distance"}
    assert (found["text"], found["page_number"], found["document_name"], found["document_id"]) == \
        ("contenuto di A", 1, "fattura.pdf", "doc-a")
    assert found["metadata"] == {"document_name": "fattura.pdf", "page_number": 1, "char_length": 14,
                                 "document_id": "doc-a", "chunk_index": 0}
    assert found["distance"] == pytest.approx(0.0, abs=1e-6)


@pytest.mark.offline
@pytest.mark.parametrize("query", ["", "   "])
def test_a_blank_query_is_refused(index, query):
    with pytest.raises(ValueError):
        index.retrieve(query, ["doc-a"], 5)


@pytest.mark.offline
def test_removing_with_a_blank_id_is_refused_and_removes_nothing(index):
    _add(index, "doc-a", "contenuto di A")
    with pytest.raises(ValueError):
        index.remove_document("  ")
    assert index.count_chunks("doc-a") == 1


# ----------------------------------------------------------------------------- tenancy: validated, not stored (ADR 0008)
@pytest.mark.offline
@pytest.mark.parametrize("call", [
    lambda i: i.add_chunks([], [], tenant_id=" "), lambda i: i.remove_document("doc-a", tenant_id=" "),
    lambda i: i.count_chunks("doc-a", tenant_id=""), lambda i: i.retrieve("importo", ["doc-a"], 5, tenant_id=" ")])
def test_a_blank_tenant_is_refused_and_touches_nothing(index, call):
    _add(index, "doc-a", "contenuto di A")
    with pytest.raises(ValueError, match="tenant_id"):
        call(index)
    assert index.count_chunks("doc-a") == 1


@pytest.mark.offline
def test_the_local_index_keeps_chunks_visible_whatever_the_tenant(index):
    """Chroma installs are single-company: no tenant is stamped, so chunks written before the keyword stay found."""
    _add(index, "doc-a", "contenuto di A")
    assert index.count_chunks("doc-a", tenant_id="tenant-b") == 1
    (found,) = index.retrieve("importo", ["doc-a"], 5, tenant_id="tenant-b")
    assert "tenant_id" not in found["metadata"]
