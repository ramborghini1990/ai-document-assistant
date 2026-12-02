"""Prep Step 3, wiring: two sessions (users) upload a file with the same name into the shared stores.

Drives the real `process_single_document`, `remove_single_document` and `_reset_vector_index_callback` of the
Streamlit module with a fake `st` (a dict with attribute access) and an in-memory Chroma. Fully offline.
"""
from types import SimpleNamespace

import chromadb
import pytest

import app.ui.streamlit_app as ui
from app.alerts.store import get_active_deadlines
from app.database.database import create_user, get_db_connection
from app.extraction.pipeline import apply_results, collect_payload, run_batch_extraction, sync_deadlines_to_db
from app.rag import retriever, vectorstore

MODULE, SCHEMA, NAME = "iso_14001", "personnel_training", "fattura.pdf"
ROUTE = (MODULE, SCHEMA)
VECTOR = [1.0, 0.0, 0.0]


class _Session(dict):
    """Stand-in for st.session_state: dict with attribute access."""

    def __getattr__(self, key):
        try:
            return self[key]
        except KeyError:
            raise AttributeError(key) from None

    def __setattr__(self, key, value):
        self[key] = value


def _new_session() -> _Session:
    return _Session(user_id=create_user(), indexed_documents={}, processing_errors={}, extracted_data={},
                    reviewed_data={}, editor_version={}, routing_plan={}, routing_overrides={}, routed_to={},
                    platform_xlsx=None, platform_docx=None, conversation_id=None)


@pytest.fixture
def world(monkeypatch):
    """Shared in-memory vector index + a fake `st`; `world.login(session)` switches the acting user."""
    client = chromadb.EphemeralClient()
    for c in client.list_collections():
        client.delete_collection(getattr(c, "name", c))
    monkeypatch.setattr(vectorstore, "get_chroma_client", lambda: client)
    monkeypatch.setattr(ui, "get_batch_embeddings", lambda texts: [VECTOR for _ in texts])
    monkeypatch.setattr(retriever, "get_batch_embeddings", lambda texts: [VECTOR for _ in texts])
    monkeypatch.setattr(ui, "load_document_content", lambda file, name: [dict(p) for p in file.pages])
    fake_st = SimpleNamespace(session_state=None)
    monkeypatch.setattr(ui, "st", fake_st)
    monkeypatch.setattr(ui, "create_conversation", lambda user_id, document_id=None: "conv")
    yield SimpleNamespace(login=lambda s: setattr(fake_st, "session_state", s), client=client)
    for c in client.list_collections():
        client.delete_collection(getattr(c, "name", c))


def _upload(session, world, text):
    world.login(session)
    ui.process_single_document(SimpleNamespace(name=NAME, pages=[{"page_number": 1, "text": text}]))
    return session.indexed_documents[NAME]["id"]


def _extract_and_sync(session, world, due):
    """Real batch path: doc_ids flow into the records, the records into the deadlines table."""
    world.login(session)
    doc = ui.st.session_state.indexed_documents

    def fake_extract(pages, schema, module_id=None, source_document="", source_document_id=None):
        fields = {
            "nominativo_dipendente": {"normalized_value": "Mario Rossi", "status": "EXTRACTED"},
            "corso_descrizione": {"normalized_value": "Primo Soccorso", "status": "EXTRACTED"},
            "data_scadenza_rinnovo": {"normalized_value": due, "status": "EXTRACTED"},
        }
        return {"records": [{"source_document": source_document, "source_document_id": source_document_id,
                             "source_page": 1, "record_key": "p1-r1", "fields": fields, "warnings": []}]}

    results = run_batch_extraction([(NAME, *ROUTE)], {NAME: doc[NAME]["pages"]}, max_workers=1,
                                   extract_fn=fake_extract, doc_ids=ui._doc_ids(doc))
    apply_results(session.extracted_data, session.reviewed_data, session.editor_version, session.routed_to, results)
    return sync_deadlines_to_db(collect_payload(session.extracted_data, session.reviewed_data), doc.keys(),
                                active_doc_ids=ui._doc_ids(doc).values())


def _index_texts(world):
    col = world.client.get_or_create_collection("document_chunks")
    return sorted(col.get()["documents"])


@pytest.mark.offline
def test_same_filename_uploads_get_distinct_ids_and_keep_each_others_chunks(world):
    a, b = _new_session(), _new_session()
    id_a = _upload(a, world, "contenuto di A")
    id_b = _upload(b, world, "contenuto di B")        # the old code deleted A's chunks here (delete by name)
    assert id_a != id_b
    assert _index_texts(world) == ["contenuto di A", "contenuto di B"]
    conn = get_db_connection()
    try:
        assert sorted(r["id"] for r in conn.execute("SELECT id FROM documents WHERE filename = ?", (NAME,))) \
            == sorted([id_a, id_b])
    finally:
        conn.close()


@pytest.mark.offline
def test_chat_scope_of_one_session_never_returns_the_other_sessions_same_name_chunks(world):
    a, b = _new_session(), _new_session()
    _upload(a, world, "contenuto di A")
    _upload(b, world, "contenuto di B")
    got = retriever.retrieve_relevant_chunks("importo", collection_name="document_chunks", top_k=10,
                                             document_ids=list(ui._doc_ids(b.indexed_documents).values()))
    assert [c["text"] for c in got] == ["contenuto di B"]


@pytest.mark.offline
def test_removing_a_document_keeps_the_other_sessions_chunks_and_deadlines(world):
    a, b = _new_session(), _new_session()
    _upload(a, world, "contenuto di A")
    _upload(b, world, "contenuto di B")
    assert _extract_and_sync(a, world, "2027-01-31") == 1
    assert _extract_and_sync(b, world, "2027-06-30") == 1
    assert sorted(d["due_date"] for d in get_active_deadlines()) == ["2027-01-31", "2027-06-30"]

    world.login(a)
    ui.remove_single_document(NAME)
    assert _index_texts(world) == ["contenuto di B"]
    assert [d["due_date"] for d in get_active_deadlines()] == ["2027-06-30"]
    assert NAME not in a.indexed_documents and NAME in b.indexed_documents


@pytest.mark.offline
def test_vector_index_reset_removes_only_this_sessions_uploads(world):
    a, b = _new_session(), _new_session()
    _upload(a, world, "contenuto di A")
    _upload(b, world, "contenuto di B")
    world.login(a)
    ui._reset_vector_index_callback()
    assert _index_texts(world) == ["contenuto di B"] and a.indexed_documents == {}


@pytest.mark.offline
def test_stale_sync_of_one_session_does_not_deactivate_the_others_deadlines(world):
    a, b = _new_session(), _new_session()
    _upload(a, world, "contenuto di A")
    _upload(b, world, "contenuto di B")
    _extract_and_sync(a, world, "2027-01-31")
    _extract_and_sync(b, world, "2027-06-30")
    a.extracted_data.clear()                                   # A's records are gone; A re-syncs
    world.login(a)
    sync_deadlines_to_db(collect_payload(a.extracted_data, a.reviewed_data), a.indexed_documents.keys(),
                         active_doc_ids=ui._doc_ids(a.indexed_documents).values())
    assert [d["due_date"] for d in get_active_deadlines()] == ["2027-06-30"]
