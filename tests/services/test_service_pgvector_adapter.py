"""`PgVectorIndex` (ADR 0008) with a recording store and embedder: what reaches the model and the database, and what
never happens silently. Real search behaviour is in `tests/storage_contract/`."""
import dataclasses
from types import SimpleNamespace

import pytest

from app.services import chat
from app.services.adapters import PgVectorIndex
from app.services.errors import AnswerFailed
from app.storage.errors import DocumentsNotIndexed, StorageError
from app.storage.pg_vectors import PostgresChunkStore
from app.storage.protocols import ChunkMatch
from fakes_support import FakeEmbedder

MODEL = "modello-a"


class Store:
    """Records every call; `missing`, `matches` and `fail` set what it answers."""

    def __init__(self):
        self.calls, self.missing, self.matches, self.fail = [], (), [], False

    def _note(self, *call):
        self.calls.append(call)
        if self.fail:
            raise StorageError("database down")

    def save(self, chunks, embeddings, *, model, tenant_id=None):
        self._note("save", len(chunks), model, tenant_id)
        return len(chunks)

    def remove_document(self, document_id, *, tenant_id=None):
        self._note("remove", document_id, tenant_id)

    def count(self, document_id, *, model, tenant_id=None):
        self._note("count", document_id, model, tenant_id)
        return 2

    def unindexed(self, document_ids, *, model, tenant_id=None):
        self._note("unindexed", tuple(document_ids), model, tenant_id)
        return self.missing

    def search(self, embedding, document_ids, top_k, *, model, tenant_id=None):
        self._note("search", tuple(document_ids), top_k, model, tenant_id)
        return self.matches


@pytest.fixture
def parts():
    store, embedder = Store(), FakeEmbedder()
    return SimpleNamespace(store=store, embedder=embedder, index=PgVectorIndex(store, embedder, MODEL))


@pytest.mark.offline
def test_every_call_reaches_the_store_with_the_model_and_the_tenant(parts):
    assert parts.index.add_chunks([{"document_id": "d1"}], [[1.0]], tenant_id="t") == 1
    assert parts.index.count_chunks("d1", tenant_id="t") == 2
    parts.index.remove_document("d1", tenant_id="t")
    parts.index.retrieve("importo", ["d1"], 3, tenant_id="t")
    assert parts.store.calls == [("save", 1, MODEL, "t"), ("count", "d1", MODEL, "t"), ("remove", "d1", "t"),
                                 ("unindexed", ("d1",), MODEL, "t"), ("search", ("d1",), 3, MODEL, "t")]
    assert parts.embedder.calls == 1


@pytest.mark.offline
def test_results_have_the_shape_of_the_local_index(parts):
    parts.store.matches = [ChunkMatch("d1", "fattura.pdf", 2, 0, "contenuto", 0.25)]
    (found,) = parts.index.retrieve("importo", ["d1"], 3)
    assert found == {"text": "contenuto", "page_number": 2, "document_name": "fattura.pdf", "document_id": "d1",
                     "chunk_index": 0, "distance": 0.25,
                     "metadata": {"document_name": "fattura.pdf", "page_number": 2, "char_length": 9,
                                  "document_id": "d1", "chunk_index": 0}}


@pytest.mark.offline
@pytest.mark.parametrize("query,ids", [("", ["d1"]), ("   ", ["d1"]), ("importo", [""]), ("importo", ["d1", " "])])
def test_a_blank_query_or_id_is_refused_without_a_model_or_database_call(query, ids):
    def never():
        raise AssertionError("a connection was opened")

    embedder = FakeEmbedder()
    with pytest.raises(ValueError):
        PgVectorIndex(PostgresChunkStore(never), embedder, MODEL).retrieve(query, ids, 3)
    assert embedder.calls == 0


@pytest.mark.offline
def test_an_empty_scope_returns_nothing_without_a_model_or_database_call(parts):
    assert parts.index.retrieve("importo", [], 3) == []
    assert parts.embedder.calls == 0 and parts.store.calls == []


@pytest.mark.offline
def test_a_live_document_without_chunks_raises_instead_of_a_partial_answer(parts):
    parts.store.missing = ("d2",)
    with pytest.raises(DocumentsNotIndexed, match="non .*indicizzati.*d2"):
        parts.index.retrieve("importo", ["d1", "d2"], 3)
    assert parts.embedder.calls == 0 and [c[0] for c in parts.store.calls] == ["unindexed"]


@pytest.mark.offline
@pytest.mark.parametrize("call", [
    lambda i: i.retrieve("importo", ["d1"], 3), lambda i: i.remove_document("d1"), lambda i: i.count_chunks("d1"),
    lambda i: i.add_chunks([{"document_id": "d1"}], [[1.0]])])
def test_a_store_failure_propagates_and_is_never_an_empty_result(parts, call):
    parts.store.fail = True
    with pytest.raises(StorageError, match="database down"):
        call(parts.index)


@pytest.mark.offline
def test_an_embedding_failure_propagates(parts):
    parts.embedder.fail = True
    with pytest.raises(RuntimeError, match="embedding service down"):
        parts.index.retrieve("importo", ["d1"], 3)


@pytest.mark.offline
def test_a_question_about_an_unindexed_document_fails_and_saves_nothing(ctx, fakes, upload):
    a = upload("a.pdf", "alfa")
    store = Store()
    store.missing = (a.document_id,)
    scoped = dataclasses.replace(ctx, index=PgVectorIndex(store, fakes.embedder, MODEL))
    conversation = chat.new_conversation(scoped)
    with pytest.raises(AnswerFailed, match="indicizzati"):
        chat.answer_question(scoped, conversation, "domanda", [a.document_id])
    assert fakes.answers.prompts == [] and chat.history(scoped, conversation) == []
