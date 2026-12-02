"""Prep Step 3: `document_id` is the identity of an upload; `document_name` is a display name only.

Covers the shared vector index (chunker, vectorstore, retriever). The deadline/record side lives in
`test_deadline_document_id.py`. Everything is offline: Chroma runs in memory, embeddings are fixed vectors.
"""
import uuid

import chromadb
import pytest

from app.rag import retriever, vectorstore
from app.rag.chunker import split_text_into_chunks

PAGES = [{"page_number": 1, "text": "Fattura n. 12 del 01/02/2026, importo 100,00 EUR."}]
ID_A, ID_B = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def index(monkeypatch):
    """A private in-memory collection name; the Chroma client is the in-memory one (no disk)."""
    client = chromadb.EphemeralClient()
    monkeypatch.setattr(vectorstore, "get_chroma_client", lambda: client)
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: [[1.0, 0.0, 0.0] for _ in texts])
    return f"test_{uuid.uuid4().hex}"


def _chunks(name: str, document_id=None, text="testo"):
    pages = [{"page_number": 1, "text": text}]
    if document_id is None:
        return split_text_into_chunks(pages, name)
    return split_text_into_chunks(pages, name, document_id=document_id)


def _store(collection: str, chunks) -> None:
    vectorstore.store_chunks_in_chromadb(chunks, [[1.0, 0.0, 0.0] for _ in chunks], collection_name=collection)


def _ids_in(collection: str):
    return {m.get("document_id") for m in vectorstore.get_or_create_collection(collection).get()["metadatas"]}


# ----------------------------------------------------------------------------- characterization (legacy)
@pytest.mark.offline
def test_chunker_without_document_id_keeps_legacy_chunk_shape():
    (chunk,) = split_text_into_chunks(PAGES, "fattura.pdf")
    assert set(chunk) == {"chunk_id", "document_name", "page_number", "text", "char_length"}


@pytest.mark.offline
def test_store_chunks_without_document_id_keeps_legacy_metadata(index):
    _store(index, _chunks("fattura.pdf"))
    (meta,) = vectorstore.get_or_create_collection(index).get()["metadatas"]
    assert meta == {"document_name": "fattura.pdf", "page_number": 1, "char_length": 5}


@pytest.mark.offline
def test_remove_by_name_still_removes_all_same_name_chunks_legacy(index):
    _store(index, _chunks("fattura.pdf") + _chunks("altro.pdf"))
    vectorstore.remove_document_from_chromadb("fattura.pdf", collection_name=index)
    col = vectorstore.get_or_create_collection(index)
    assert [m["document_name"] for m in col.get()["metadatas"]] == ["altro.pdf"]


# ----------------------------------------------------------------------------- chunker
@pytest.mark.offline
def test_chunker_with_document_id_tags_every_chunk():
    pages = [{"page_number": 1, "text": "abcdefghij" * 30}, {"page_number": 2, "text": "breve"}]
    chunks = split_text_into_chunks(pages, "fattura.pdf", chunk_size=100, chunk_overlap=10, document_id=ID_A)
    assert len(chunks) > 2
    assert {c["document_id"] for c in chunks} == {ID_A}
    assert {c["document_name"] for c in chunks} == {"fattura.pdf"}      # the display name is still there


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "   "])
def test_chunker_rejects_blank_document_id(bad):
    with pytest.raises(ValueError, match="document_id"):
        split_text_into_chunks(PAGES, "fattura.pdf", document_id=bad)


# ----------------------------------------------------------------------------- vectorstore
@pytest.mark.offline
def test_store_chunks_writes_document_id_metadata(index):
    _store(index, _chunks("fattura.pdf", ID_A))
    (meta,) = vectorstore.get_or_create_collection(index).get()["metadatas"]
    assert meta["document_id"] == ID_A and meta["document_name"] == "fattura.pdf"


@pytest.mark.offline
def test_two_documents_same_filename_coexist_in_index(index):
    _store(index, _chunks("fattura.pdf", ID_A, "testo di A"))
    _store(index, _chunks("fattura.pdf", ID_B, "testo di B"))
    assert vectorstore.get_or_create_collection(index).count() == 2
    assert _ids_in(index) == {ID_A, ID_B}


@pytest.mark.offline
def test_remove_by_document_id_keeps_same_name_other_document(index):
    _store(index, _chunks("fattura.pdf", ID_A) + _chunks("fattura.pdf", ID_B))
    vectorstore.remove_document_from_chromadb(collection_name=index, document_id=ID_A)
    assert _ids_in(index) == {ID_B}


@pytest.mark.offline
def test_remove_by_document_id_does_not_touch_legacy_chunks_with_the_same_name(index):
    """Chunks stored before Step 3 carry no id. The name is ambiguous, so an id-scoped delete leaves them."""
    _store(index, _chunks("fattura.pdf") + _chunks("fattura.pdf", ID_A))
    vectorstore.remove_document_from_chromadb(collection_name=index, document_id=ID_A)
    assert _ids_in(index) == {None}


@pytest.mark.offline
def test_remove_with_name_and_id_deletes_by_id_only(index):
    _store(index, _chunks("fattura.pdf", ID_A) + _chunks("fattura.pdf", ID_B))
    vectorstore.remove_document_from_chromadb("fattura.pdf", collection_name=index, document_id=ID_A)
    assert _ids_in(index) == {ID_B}


class _RecordingFailingCollection:
    def __init__(self):
        self.delete_calls = []

    def delete(self, **kwargs):
        self.delete_calls.append(kwargs)
        raise RuntimeError("delete failed")


@pytest.mark.offline
def test_remove_by_document_id_never_falls_back_to_name_on_failure(monkeypatch, caplog):
    col = _RecordingFailingCollection()
    monkeypatch.setattr(vectorstore, "get_or_create_collection", lambda name="x": col)
    with caplog.at_level("WARNING", logger="app.rag.vectorstore"):
        vectorstore.remove_document_from_chromadb("fattura.pdf", document_id=ID_A)   # must not raise
    assert col.delete_calls == [{"where": {"document_id": ID_A}}]                    # one call, by id, no retry
    assert any(ID_A in r.getMessage() and "delete failed" in r.getMessage() for r in caplog.records)


@pytest.mark.offline
@pytest.mark.parametrize("kwargs", [{}, {"document_id": ""}, {"document_id": "  "}, {"document_name": ""}])
def test_remove_document_requires_a_real_name_or_document_id(index, kwargs):
    _store(index, _chunks("fattura.pdf", ID_A))
    with pytest.raises(ValueError, match="document_name or document_id"):
        vectorstore.remove_document_from_chromadb(collection_name=index, **kwargs)
    assert _ids_in(index) == {ID_A}                                                  # nothing was deleted


# ----------------------------------------------------------------------------- retriever
@pytest.mark.offline
def test_retrieval_by_document_ids_never_returns_same_name_other_document(index):
    _store(index, _chunks("fattura.pdf", ID_A, "testo di A") + _chunks("fattura.pdf", ID_B, "testo di B"))
    got = retriever.retrieve_relevant_chunks("importo", collection_name=index, top_k=10, document_ids=[ID_B])
    assert [c["text"] for c in got] == ["testo di B"]
    assert got[0]["document_id"] == ID_B and got[0]["document_name"] == "fattura.pdf"
    both = retriever.retrieve_relevant_chunks("importo", collection_name=index, top_k=10, document_ids=[ID_A, ID_B])
    assert sorted(c["text"] for c in both) == ["testo di A", "testo di B"]


@pytest.mark.offline
def test_retrieval_with_empty_document_ids_returns_nothing_not_everything(index, monkeypatch):
    _store(index, _chunks("fattura.pdf", ID_A))
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: pytest.fail("must not embed or search"))
    assert retriever.retrieve_relevant_chunks("importo", collection_name=index, document_ids=[]) == []


@pytest.mark.offline
def test_retrieval_rejects_names_and_ids_together_and_blank_ids(index):
    _store(index, _chunks("fattura.pdf", ID_A))
    with pytest.raises(ValueError, match="document_names.*document_ids"):
        retriever.retrieve_relevant_chunks("q", collection_name=index, document_names=["fattura.pdf"],
                                           document_ids=[ID_A])
    with pytest.raises(ValueError, match="document_ids"):
        retriever.retrieve_relevant_chunks("q", collection_name=index, document_ids=[ID_A, ""])


@pytest.mark.offline
def test_retrieval_by_name_keeps_legacy_behaviour_and_shape(index):
    _store(index, _chunks("fattura.pdf", text="legacy") + _chunks("altro.pdf", text="altro"))
    got = retriever.retrieve_relevant_chunks("q", collection_name=index, top_k=10, document_names=["fattura.pdf"])
    assert [c["text"] for c in got] == ["legacy"]
    assert "document_id" not in got[0]                                               # not invented for legacy chunks
