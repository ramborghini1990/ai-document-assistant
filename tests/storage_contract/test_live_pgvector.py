"""The `pgvector` index against a real server (ADR 0008): tenant isolation, constraints, models and removal. Opt-in:
only collected with `TEST_DATABASE_URL` (image `pgvector/pgvector:pg16`); one throw-away schema per test."""
import dataclasses
import os
import threading
from datetime import date, datetime
from functools import partial
from types import SimpleNamespace

import pytest

from app.services import adapters, chat, identity, ingestion
from app.services.adapters import PgVectorIndex
from app.services.context import ServiceContext
from app.services.errors import NoDocuments
from app.storage import pg_connection
from app.storage.errors import DocumentsNotIndexed, EmbeddingDimensionMismatch, NotFound
from app.storage.factory import build_postgres_repositories
from app.storage.pg_schema import ensure_postgres_tables
from app.storage.pg_vectors import PostgresChunkStore
from contract_support import admin_connection, refusal_reason, throwaway_schema
from fakes_support import FakeAnswers, FakeEmbedder, FakeExtractor, FakeLoader

TEST_URL = os.getenv("TEST_DATABASE_URL")
LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test
MODEL = "modello-a"

pytestmark = pytest.mark.postgres


@pytest.fixture
def server(monkeypatch):
    reason = refusal_reason(TEST_URL, LIVE_URL)
    if reason:
        pytest.fail(reason)
    with throwaway_schema(TEST_URL) as target:
        monkeypatch.setenv("DATABASE_URL", target.app_url)
        ensure_postgres_tables()
        ensure_postgres_tables()                                  # a second start changes nothing
        try:
            yield SimpleNamespace(repos=build_postgres_repositories(), store=PostgresChunkStore(),
                                  admin=partial(admin_connection, target.admin_url))
        finally:
            pg_connection.close_pool()


def _document(server, tenant="a", name="fattura.pdf"):
    user = server.repos.users.create(tenant_id=tenant)
    return server.repos.documents.add(user, name, tenant_id=tenant).document_id


def _chunk(document_id, text="testo", page=1):
    return {"document_id": document_id, "page_number": page, "text": text}


def _indexed(server, tenant="a", text="testo", vector=(1.0, 0.0), model=MODEL):
    document = _document(server, tenant)
    server.store.save([_chunk(document, text)], [list(vector)], model=model, tenant_id=tenant)
    return document


def _rows(server):
    with server.admin() as db:
        return db.execute("SELECT tenant_id, document_id, embedding_model FROM document_chunks "
                          "ORDER BY document_id, chunk_index").fetchall()


def test_another_tenant_cannot_search_count_or_remove_a_chunk(server):
    theirs = _indexed(server, "a")
    assert server.store.search([1.0, 0.0], [theirs], 5, model=MODEL, tenant_id="b") == []
    assert server.store.count(theirs, model=MODEL, tenant_id="b") == 0
    assert server.store.unindexed([theirs], model=MODEL, tenant_id="b") == ()          # not even "it has no vectors"
    server.store.remove_document(theirs, tenant_id="b")
    assert server.store.count(theirs, model=MODEL, tenant_id="a") == 1


def test_a_search_across_both_tenants_ids_returns_only_the_callers(server):
    mine, theirs = _indexed(server, "a", "mio"), _indexed(server, "b", "suo")
    assert [m.text for m in server.store.search([1.0, 0.0], [mine, theirs], 5, model=MODEL, tenant_id="a")] == ["mio"]


def test_another_tenant_cannot_add_chunks_to_a_document(server):
    theirs = _indexed(server, "a", "originale")
    mine = _document(server, "b")
    with pytest.raises(NotFound):
        server.store.save([_chunk(mine, "mio"), _chunk(theirs, "intruso")], [[1.0, 0.0], [1.0, 0.0]], model=MODEL,
                          tenant_id="b")
    assert [(r["tenant_id"], r["document_id"]) for r in _rows(server)] == [("a", theirs)]      # nothing of the batch either


def test_the_database_rejects_a_cross_tenant_chunk_row(server):
    import psycopg

    theirs = _document(server, "a")
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        with server.admin() as db:                      # the administrator: only the foreign key can refuse this
            db.execute("INSERT INTO document_chunks (tenant_id, document_id, embedding_model, chunk_index, "
                       "page_number, text_utf8, embedding) VALUES ('b', %s, 'm', 0, 1, ''::bytea, '[1]')", (theirs,))
    assert _rows(server) == []


def test_chunks_of_another_model_are_never_compared(server):
    old = _indexed(server, text="vecchio", vector=(1.0, 0.0, 0.0), model="modello-vecchio")
    new = _indexed(server, text="nuovo")
    found = server.store.search([1.0, 0.0], [old, new], 5, model=MODEL, tenant_id="a")
    assert [m.text for m in found] == ["nuovo"]
    assert server.store.unindexed([old, new], model=MODEL, tenant_id="a") == (old,)
    with pytest.raises(DocumentsNotIndexed, match=old):
        PgVectorIndex(server.store, FakeEmbedder(), MODEL).retrieve("importo", [old, new], 5, tenant_id="a")


def test_a_different_dimension_for_the_same_model_is_refused(server):
    _indexed(server)
    other = _document(server)
    with pytest.raises(EmbeddingDimensionMismatch):
        server.store.save([_chunk(other)], [[1.0, 0.0, 0.0]], model=MODEL, tenant_id="a")
    assert server.store.count(other, model=MODEL, tenant_id="a") == 0


def test_concurrent_saves_cannot_mix_dimensions(server):
    """A writer that has not committed yet holds the (tenant, model) lock: the next one waits, then sees its rows."""
    first, second = _document(server), _document(server)
    outcome = []

    def save_second():
        try:
            outcome.append(server.store.save([_chunk(second)], [[1.0, 0.0]], model=MODEL, tenant_id="a"))
        except Exception as exc:  # noqa: BLE001 - inspected below
            outcome.append(exc)

    writer = threading.Thread(target=save_second, daemon=True)
    with server.admin() as pending:                                  # the first writer, caught just before its commit
        pending.execute("SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))", ("a", MODEL))
        pending.execute("INSERT INTO document_chunks (tenant_id, document_id, embedding_model, chunk_index, "
                        "page_number, text_utf8, embedding) VALUES ('a', %s, %s, 0, 1, ''::bytea, '[1,0,0]')",
                        (first, MODEL))
        writer.start()
        writer.join(timeout=2)
        assert writer.is_alive(), f"the second writer did not wait: {outcome}"
    writer.join(timeout=20)
    assert len(outcome) == 1 and isinstance(outcome[0], EmbeddingDimensionMismatch), outcome
    assert [r["document_id"] for r in _rows(server)] == [first]


def test_a_query_of_another_dimension_raises(server):
    import psycopg

    document = _indexed(server)
    with pytest.raises(psycopg.DataError, match="dimensions"):
        server.store.search([1.0, 0.0, 0.0], [document], 5, model=MODEL, tenant_id="a")


def test_gemini_sized_vectors_are_stored_and_searched(server):
    document = _indexed(server, vector=[0.5] * 3072)
    (found,) = server.store.search([0.5] * 3072, [document], 5, model=MODEL, tenant_id="a")
    assert found.distance == pytest.approx(0.0, abs=1e-5)


def test_a_removed_document_is_never_retrieved(server):
    document, kept = _indexed(server, text="rimosso"), _indexed(server, text="rimasto")
    server.repos.documents.mark_removed(document, tenant_id="a")                      # deletes the chunks itself
    assert [r["document_id"] for r in _rows(server)] == [kept]
    assert [m.text for m in server.store.search([1.0, 0.0], [document, kept], 5, model=MODEL,
                                                tenant_id="a")] == ["rimasto"]
    with pytest.raises(NotFound):
        server.store.save([_chunk(document)], [[1.0, 0.0]], model=MODEL, tenant_id="a")


def test_re_adding_a_document_replaces_its_chunks(server):
    document = _indexed(server, text="prima")
    server.store.save([_chunk(document, "uno"), _chunk(document, "due", 2)], [[1.0, 0.0], [0.0, 1.0]], model=MODEL,
                      tenant_id="a")
    found = server.store.search([1.0, 0.0], [document], 5, model=MODEL, tenant_id="a")
    assert [(m.text, m.page_number, m.chunk_index, m.filename) for m in found] == [
        ("uno", 1, 0, "fattura.pdf"), ("due", 2, 1, "fattura.pdf")]


def test_a_failed_insert_keeps_the_previous_chunks(server):
    import psycopg

    document = _indexed(server, text="prima")
    with pytest.raises(psycopg.DatabaseError):                      # more dimensions than the server accepts
        server.store.save([_chunk(document, "dopo")], [[1.0] * 16001], model=MODEL, tenant_id="a")
    assert [m.text for m in server.store.search([1.0, 0.0], [document], 5, model=MODEL, tenant_id="a")] == ["prima"]


def test_nul_characters_round_trip(server):
    document = _indexed(server, text="a\x00b è")
    (found,) = server.store.search([1.0, 0.0], [document], 5, model=MODEL, tenant_id="a")
    assert found.text == "a\x00b è"


def test_every_method_works_on_a_pool_of_one(server, monkeypatch):
    monkeypatch.setenv("DB_POOL_MIN_SIZE", "1")
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "1")
    document = _document(server)
    assert pg_connection.open_pool()
    index = PgVectorIndex(server.store, FakeEmbedder(), MODEL)
    index.add_chunks([_chunk(document)], [[1.0, 0.0, 0.0]], tenant_id="a")
    assert index.count_chunks(document, tenant_id="a") == 1
    assert len(index.retrieve("importo", [document], 5, tenant_id="a")) == 1
    index.remove_document(document, tenant_id="a")
    assert index.count_chunks(document, tenant_id="a") == 0


def test_upload_question_and_removal_through_the_services(server):
    answers = FakeAnswers()
    context = ServiceContext(
        repos=server.repos, loader=FakeLoader(), embedder=FakeEmbedder(),
        index=PgVectorIndex(server.store, FakeEmbedder(), MODEL), answers=answers, extract_fn=FakeExtractor(),
        today=lambda: date(2026, 12, 4), now=lambda: datetime(2026, 12, 4, 10, 0), tenant_id="a"
    ).for_user("revisore@azienda")
    identity.ensure_user(context, context.user_id)
    upload = SimpleNamespace(name="attestato.pdf", pages=[{"page_number": 3, "text": "Mario Rossi"}])
    document = ingestion.ingest_document(context, upload, "attestato.pdf").document_id
    assert ingestion.list_workspace(context, [document])[0].chunks == 1

    conversation = chat.new_conversation(context)
    chat.answer_question(context, conversation, "chi?", [document])
    assert "Mario Rossi" in answers.prompts[-1] and "attestato.pdf" in answers.prompts[-1]
    other = dataclasses.replace(context, tenant_id="b")
    with pytest.raises(NotFound):
        ingestion.remove_document(other, document)

    ingestion.remove_document(context, document)
    assert _rows(server) == []
    with pytest.raises(NoDocuments):
        chat.answer_question(context, conversation, "chi?", [document])


# ----------------------------------------------------------------------------- hybrid retrieval (ADR 0017)
class _QueryEmbedder:
    """Every question points along the first axis."""

    def embed(self, texts):
        return [[1.0, 0.0] for _ in texts]


def _registry(server, tenant, texts, vectors, model=MODEL):
    document = _document(server, tenant, "registro.pdf")
    server.store.save([_chunk(document, text, page=n) for n, text in enumerate(texts, 1)], vectors, model=model,
                      tenant_id=tenant)
    return document


EXACT = "elenco 16.01.04* batterie al piombo"
NEAR = [[1.0, 0.1 * n] for n in range(1, 6)]


def test_scan_text_pages_by_key_in_order_and_reads_one_model_of_the_callers_live_documents(server):
    document = _registry(server, "a", [f"voce {n}" for n in range(5)], NEAR)
    _registry(server, "a", ["altro modello"], [[1.0, 0.0, 0.0]], model="modello-vecchio")
    first = server.store.scan_text([document], model=MODEL, limit=2, tenant_id="a")
    second = server.store.scan_text([document], model=MODEL, limit=2, after=(first[-1].document_id, first[-1].chunk_index),
                                    tenant_id="a")
    rest = server.store.scan_text([document], model=MODEL, limit=2, after=(second[-1].document_id,
                                                                           second[-1].chunk_index), tenant_id="a")
    assert [(c.chunk_index, c.text, c.page_number) for c in first + second + rest] == \
        [(n, f"voce {n}", n + 1) for n in range(5)]
    assert (len(first), len(second), len(rest)) == (2, 2, 1)
    assert first[0].filename == "registro.pdf"


def test_scan_text_and_fetch_matches_never_cross_tenants(server):
    mine, theirs = _registry(server, "a", ["mio"], [[1.0, 0.0]]), _registry(server, "b", ["suo"], [[1.0, 0.0]])
    assert [c.text for c in server.store.scan_text([mine, theirs], model=MODEL, limit=10, tenant_id="a")] == ["mio"]
    assert server.store.scan_text([theirs], model=MODEL, limit=10, tenant_id="a") == []
    assert [m.text for m in server.store.fetch_matches([1.0, 0.0], [(mine, 0), (theirs, 0)], model=MODEL,
                                                       tenant_id="a")] == ["mio"]


def test_fetch_matches_reports_the_same_distance_as_the_search(server):
    document = _registry(server, "a", ["uno", "due"], [[1.0, 0.0], [1.0, 1.0]])
    searched = {m.chunk_index: m.distance for m in server.store.search([1.0, 0.0], [document], 5, model=MODEL,
                                                                       tenant_id="a")}
    fetched = server.store.fetch_matches([1.0, 0.0], [(document, 1), (document, 0), (document, 9)], model=MODEL,
                                         tenant_id="a")
    assert {m.chunk_index: m.distance for m in fetched} == pytest.approx(searched)         # chunk 9 does not exist: absent
    assert [m.chunk_index for m in fetched] == [0, 1]                                      # nearest first


def test_hybrid_finds_the_exact_code_the_vector_search_misses(server):
    document = _registry(server, "a", [f"paragrafo generico {n}" for n in range(5)] + [EXACT], NEAR + [[0.0, 1.0]])
    index = PgVectorIndex(server.store, _QueryEmbedder(), MODEL)
    dense = server.store.search([1.0, 0.0], [document], 2, model=MODEL, tenant_id="a")
    assert EXACT not in [m.text for m in dense]                                  # the vector search alone misses it
    assert [c["text"] for c in index.retrieve("codice 16.01.04*", [document], 1, tenant_id="a")] == [EXACT]


def test_hybrid_never_returns_another_tenants_chunk_even_when_given_its_id(server):
    mine = _registry(server, "a", ["paragrafo generico", "nessun codice"], [[1.0, 0.0], [0.5, 0.5]])
    theirs = _registry(server, "b", [EXACT], [[0.0, 1.0]])
    found = PgVectorIndex(server.store, _QueryEmbedder(), MODEL).retrieve("codice 16.01.04*", [mine, theirs], 5,
                                                                          tenant_id="a")
    assert found and {c["document_id"] for c in found} == {mine}


def test_hybrid_never_returns_a_removed_document(server):
    document = _registry(server, "a", ["paragrafo generico", EXACT], [[1.0, 0.0], [0.0, 1.0]])
    index = PgVectorIndex(server.store, _QueryEmbedder(), MODEL)
    server.repos.documents.mark_removed(document, tenant_id="a")
    assert index.retrieve("codice 16.01.04*", [document], 5, tenant_id="a") == []


def test_hybrid_reads_every_page_of_a_real_scope(server, monkeypatch):
    monkeypatch.setattr(adapters, "SCAN_PAGE_SIZE", 2)
    document = _registry(server, "a", [f"paragrafo generico {n}" for n in range(4)] + [EXACT], NEAR[:4] + [[0.0, 1.0]])
    found = PgVectorIndex(server.store, _QueryEmbedder(), MODEL).retrieve("codice 16.01.04*", [document], 1, tenant_id="a")
    assert [c["text"] for c in found] == [EXACT]
