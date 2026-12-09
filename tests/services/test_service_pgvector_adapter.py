"""`PgVectorIndex` (ADR 0008) with a recording store and embedder: what reaches the model and the database, and what
never happens silently. Real search behaviour is in `tests/storage_contract/`."""
import dataclasses
from types import SimpleNamespace

import pytest

from app.rag.hybrid import SCAN_PAGE_SIZE
from app.services import adapters, chat
from app.services.adapters import PgVectorIndex
from app.services.errors import AnswerFailed
from app.storage.errors import DocumentsNotIndexed, StorageError
from app.storage.pg_vectors import PostgresChunkStore
from app.storage.protocols import ChunkMatch, ChunkText
from fakes_support import FakeEmbedder

MODEL = "modello-a"


@pytest.fixture(autouse=True)
def _default_mode(monkeypatch):
    for name in ("RAG_RETRIEVAL_MODE", "RAG_RRF_K", "RAG_HYBRID_POOL"):
        monkeypatch.delenv(name, raising=False)


class Store:
    """Records every call; `missing`, `matches`, `texts`, `fetched` and `fail` (`True`, or the name of one method) set what
    it answers. `texts` is what the lexical scan reads, `fetched` what `fetch_matches` can find."""

    def __init__(self):
        self.calls, self.missing, self.matches, self.fail = [], (), [], False
        self.texts, self.fetched = [], []

    def _note(self, *call):
        self.calls.append(call)
        if self.fail is True or self.fail == call[0]:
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

    def scan_text(self, document_ids, *, model, limit, after=None, tenant_id=None):
        self._note("scan_text", tuple(document_ids), limit, after, model, tenant_id)
        rows = sorted((c for c in self.texts if c.document_id in document_ids), key=lambda c: (c.document_id, c.chunk_index))
        return [c for c in rows if after is None or (c.document_id, c.chunk_index) > after][:limit]

    def fetch_matches(self, embedding, keys, *, model, tenant_id=None):
        self._note("fetch_matches", tuple(keys), model, tenant_id)
        return [m for m in self.fetched if (m.document_id, m.chunk_index) in set(keys)]


@pytest.fixture
def parts():
    store, embedder = Store(), FakeEmbedder()
    return SimpleNamespace(store=store, embedder=embedder, index=PgVectorIndex(store, embedder, MODEL))


@pytest.mark.offline
def test_every_call_reaches_the_store_with_the_model_and_the_tenant(parts, monkeypatch):
    monkeypatch.setenv("RAG_RETRIEVAL_MODE", "dense")                    # the dense-only sequence, exactly as before ADR 0017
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


# ----------------------------------------------------------------------------- hybrid retrieval (ADR 0017)
CODE_QUERY = "codice 16.01.04*"


def _text(document_id, index, text, page=1):
    return ChunkText(document_id, "registro.pdf", page, index, text)


@pytest.mark.offline
def test_hybrid_mode_checks_indexing_first_embeds_once_and_scans_after_the_dense_search(parts):
    parts.index.retrieve("importo", ["d1", "d2"], 3, tenant_id="t")
    assert parts.store.calls == [("unindexed", ("d1", "d2"), MODEL, "t"),
                                 ("search", ("d1", "d2"), 20, MODEL, "t"),         # the pool: at least 20, 2 * top_k
                                 ("scan_text", ("d1", "d2"), SCAN_PAGE_SIZE, None, MODEL, "t")]
    assert parts.embedder.calls == 1


@pytest.mark.offline
def test_the_pool_follows_the_settings_and_is_never_below_twice_top_k(parts, monkeypatch):
    monkeypatch.setenv("RAG_HYBRID_POOL", "5")
    parts.index.retrieve("importo", ["d1"], 4)
    parts.index.retrieve("importo", ["d1"], 2)
    assert [c[2] for c in parts.store.calls if c[0] == "search"] == [8, 5]


@pytest.mark.offline
def test_an_exact_code_found_only_by_the_lexical_scan_is_fetched_with_its_real_distance(parts):
    parts.store.matches = [ChunkMatch("d1", "registro.pdf", 1, n, f"paragrafo generico {n}", 0.01 * n) for n in range(4)]
    parts.store.texts = [_text("d1", n, f"paragrafo generico {n}") for n in range(4)] + \
        [_text("d1", 9, "elenco 16.01.04* batterie", page=3)]
    parts.store.fetched = [ChunkMatch("d1", "registro.pdf", 3, 9, "elenco 16.01.04* batterie", 0.8)]
    found = parts.index.retrieve(CODE_QUERY, ["d1"], 2)
    assert len(found) == 2
    exact = next(c for c in found if "16.01.04*" in c["text"])
    assert (exact["distance"], exact["chunk_index"], exact["page_number"], exact["document_id"]) == (0.8, 9, 3, "d1")
    assert exact["metadata"] == {"document_name": "registro.pdf", "page_number": 3, "char_length": 25,
                                 "document_id": "d1", "chunk_index": 9}
    assert [c[:2] for c in parts.store.calls if c[0] == "fetch_matches"] == [("fetch_matches", (("d1", 9),))]


@pytest.mark.offline
def test_a_chunk_the_dense_search_already_returned_is_not_fetched_again(parts):
    parts.store.matches = [ChunkMatch("d1", "registro.pdf", 1, 0, "elenco 16.01.04* batterie", 0.3)]
    parts.store.texts = [_text("d1", 0, "elenco 16.01.04* batterie")]
    (found,) = parts.index.retrieve(CODE_QUERY, ["d1"], 3)
    assert found["distance"] == 0.3 and "fetch_matches" not in [c[0] for c in parts.store.calls]


@pytest.mark.offline
def test_a_chunk_removed_between_the_scan_and_the_fetch_is_left_out_not_invented(parts):
    parts.store.texts = [_text("d1", 4, "elenco 16.01.04* batterie")]
    assert parts.index.retrieve(CODE_QUERY, ["d1"], 3) == []                    # `fetched` is empty: it is gone


@pytest.mark.offline
def test_the_scan_reads_every_page_by_key_and_stops_on_a_short_page(parts, monkeypatch):
    monkeypatch.setattr(adapters, "SCAN_PAGE_SIZE", 2)
    parts.store.texts = [_text("d1", n, f"voce {n}") for n in range(5)]
    parts.index.retrieve("importo", ["d1"], 3)
    assert [c[2:4] for c in parts.store.calls if c[0] == "scan_text"] == [(2, None), (2, ("d1", 1)), (2, ("d1", 3))]


@pytest.mark.offline
def test_the_lexical_scan_never_asks_outside_the_given_ids_and_keeps_the_tenant(parts):
    parts.index.retrieve("importo", ["d1", "d2"], 3, tenant_id="t")
    (scan,) = [c for c in parts.store.calls if c[0] == "scan_text"]
    assert scan[1] == ("d1", "d2") and scan[-1] == "t" and scan[-2] == MODEL


@pytest.mark.offline
def test_a_question_without_a_lexical_match_returns_the_dense_result_untouched(parts):
    parts.store.matches = [ChunkMatch("d1", "registro.pdf", 1, n, f"testo {n}", 0.1 * n) for n in range(5)]
    parts.store.texts = [_text("d1", n, f"testo {n}") for n in range(5)]
    found = parts.index.retrieve("quanto pesa lo scarto", ["d1"], 3)
    assert [c["text"] for c in found] == ["testo 0", "testo 1", "testo 2"]
    assert [c["distance"] for c in found] == [0.0, 0.1, 0.2]


@pytest.mark.offline
def test_a_store_failure_in_the_lexical_leg_raises_and_returns_nothing(parts):
    parts.store.fail = "scan_text"
    parts.store.matches = [ChunkMatch("d1", "registro.pdf", 1, 0, "testo", 0.1)]
    with pytest.raises(StorageError, match="database down"):
        parts.index.retrieve("importo", ["d1"], 3)


@pytest.mark.offline
def test_a_store_failure_in_the_fetch_raises(parts):
    parts.store.fail = "fetch_matches"
    parts.store.texts = [_text("d1", 4, "elenco 16.01.04* batterie")]
    with pytest.raises(StorageError, match="database down"):
        parts.index.retrieve(CODE_QUERY, ["d1"], 3)


@pytest.mark.offline
def test_a_missing_document_still_refuses_before_any_scan_or_search(parts):
    parts.store.missing = ("d2",)
    with pytest.raises(DocumentsNotIndexed):
        parts.index.retrieve(CODE_QUERY, ["d1", "d2"], 3)
    assert [c[0] for c in parts.store.calls] == ["unindexed"] and parts.embedder.calls == 0


@pytest.mark.offline
def test_a_bad_mode_setting_stops_the_search_before_any_call(parts, monkeypatch):
    monkeypatch.setenv("RAG_RETRIEVAL_MODE", "lexical")
    with pytest.raises(ValueError, match="RAG_RETRIEVAL_MODE"):
        parts.index.retrieve("importo", ["d1"], 3)
    assert parts.store.calls == [] and parts.embedder.calls == 0
