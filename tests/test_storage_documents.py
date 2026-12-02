"""DocumentRepository (SQLite): identity, tenant isolation, soft delete and persisted page text."""
import io
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.database.database import create_document, create_user
from app.domain.models import DocumentRef
from app.storage.connection import connection
from app.storage.errors import DocumentIdConflict, NotFound
from app.storage.sqlite_documents import SqliteDocumentRepository

PAGES = [
    {"page_number": 1, "text": "Autorizzazione n. 123 — scadenza 31/12/2027.", "is_scanned": False},
    {"page_number": 2, "text": "Qualità dell'aria: 3 mg/m³ è ≤ limite.", "is_scanned": True},
]


@pytest.fixture
def repo():
    return SqliteDocumentRepository()


@pytest.fixture
def user_id():
    return create_user()


def _count(sql, params=()):
    with connection() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ----------------------------------------------------------------------------- identity
@pytest.mark.offline
def test_add_get_roundtrip(repo, user_id):
    doc = repo.add(user_id, "fattura.pdf", tenant_id="t1")
    assert str(uuid.UUID(doc.document_id)) == doc.document_id
    got = repo.get(doc.document_id, tenant_id="t1")
    assert got == doc
    assert (got.filename, got.user_id, got.tenant_id, got.removed_at) == ("fattura.pdf", user_id, "t1", None)
    assert got.uploaded_at


@pytest.mark.offline
def test_add_stamps_uploaded_at_from_the_injected_utc_clock(user_id):
    moment = datetime(2026, 12, 2, 10, 30, tzinfo=timezone(timedelta(hours=1)))
    doc = SqliteDocumentRepository(clock=lambda: moment).add(user_id, "a.pdf", tenant_id="t1")
    assert doc.uploaded_at == "2026-12-02T09:30:00.000000+00:00"
    assert SqliteDocumentRepository().get(doc.document_id, tenant_id="t1") == doc


@pytest.mark.offline
def test_add_with_a_naive_clock_is_rejected_and_writes_nothing(user_id):
    naive = SqliteDocumentRepository(clock=lambda: datetime(2026, 12, 2, 10, 30))
    with pytest.raises(ValueError, match="timezone"):
        naive.add(user_id, "a.pdf", tenant_id="t1")
    assert _count("SELECT COUNT(*) FROM documents WHERE tenant_id = ?", ("t1",)) == 0


@pytest.mark.offline
def test_tenant_defaults_to_the_configured_default(repo, user_id, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme-srl")
    doc = repo.add(user_id, "a.pdf")
    assert doc.tenant_id == "acme-srl"
    assert repo.get(doc.document_id) == doc
    assert repo.get(doc.document_id, tenant_id="other") is None


@pytest.mark.offline
def test_same_filename_two_uploads_get_distinct_ids(repo, user_id):
    first = repo.add(user_id, "fattura.pdf")
    second = repo.add(user_id, "fattura.pdf")
    assert first.document_id != second.document_id
    assert {d.document_id for d in repo.list_documents()} == {first.document_id, second.document_id}


@pytest.mark.offline
def test_add_accepts_a_caller_generated_id(repo, user_id):
    doc_id = str(uuid.uuid4())
    assert repo.add(user_id, "a.pdf", document_id=doc_id).document_id == doc_id


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "  "])
def test_add_blank_document_id_rejected(repo, user_id, bad):
    with pytest.raises(ValueError, match="document_id"):
        repo.add(user_id, "a.pdf", document_id=bad)
    assert repo.list_documents() == []


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "  ", None])
def test_add_blank_filename_or_user_rejected(repo, user_id, bad):
    with pytest.raises(ValueError, match="filename"):
        repo.add(user_id, bad)
    with pytest.raises(ValueError, match="user_id"):
        repo.add(bad, "a.pdf")


@pytest.mark.offline
def test_add_blank_tenant_rejected_and_never_defaults(repo, user_id):
    with pytest.raises(ValueError, match="tenant_id"):
        repo.add(user_id, "a.pdf", tenant_id=" ")
    assert repo.list_documents() == []


@pytest.mark.offline
def test_add_duplicate_id_same_tenant_rejected_without_overwrite(repo, user_id):
    first = repo.add(user_id, "original.pdf", tenant_id="t1")
    with pytest.raises(DocumentIdConflict):
        repo.add(user_id, "other.pdf", document_id=first.document_id, tenant_id="t1")
    assert repo.get(first.document_id, tenant_id="t1") == first


@pytest.mark.offline
def test_add_id_owned_by_other_tenant_raises_conflict_and_leaves_original(repo, user_id):
    first = repo.add(user_id, "original.pdf", tenant_id="t1")
    with pytest.raises(DocumentIdConflict):
        repo.add(user_id, "hijack.pdf", document_id=first.document_id, tenant_id="t2")
    assert repo.get(first.document_id, tenant_id="t1") == first
    assert repo.get(first.document_id, tenant_id="t2") is None


@pytest.mark.offline
def test_add_unknown_user_rejected(repo):
    with pytest.raises(NotFound, match="user"):
        repo.add("no-such-user", "a.pdf")
    assert repo.list_documents() == []


# ----------------------------------------------------------------------------- tenant scoping
@pytest.mark.offline
def test_get_and_list_are_tenant_scoped(repo, user_id):
    a = repo.add(user_id, "a.pdf", tenant_id="t1")
    b = repo.add(user_id, "b.pdf", tenant_id="t2")
    assert repo.get(a.document_id, tenant_id="t2") is None
    assert repo.list_documents(tenant_id="t1") == [a]
    assert repo.list_documents(tenant_id="t2") == [b]


@pytest.mark.offline
def test_legacy_null_tenant_row_is_invisible_to_the_repository(repo, user_id):
    legacy_id = create_document(user_id, "legacy.pdf")          # legacy writer: tenant_id stays NULL
    assert repo.get(legacy_id) is None
    assert repo.list_documents() == []
    with pytest.raises(NotFound):
        repo.mark_removed(legacy_id)


# ----------------------------------------------------------------------------- soft delete
@pytest.mark.offline
def test_mark_removed_hides_the_document_but_keeps_the_row(repo, user_id):
    doc = repo.add(user_id, "a.pdf", tenant_id="t1")
    repo.mark_removed(doc.document_id, tenant_id="t1")
    assert repo.get(doc.document_id, tenant_id="t1") is None
    assert repo.list_documents(tenant_id="t1") == []
    kept = repo.get(doc.document_id, tenant_id="t1", include_removed=True)
    assert kept is not None and kept.removed_at
    assert repo.list_documents(tenant_id="t1", include_removed=True) == [kept]


@pytest.mark.offline
def test_mark_removed_is_idempotent_and_keeps_the_first_timestamp(repo, user_id):
    doc = repo.add(user_id, "a.pdf")
    repo.mark_removed(doc.document_id)
    first = repo.get(doc.document_id, include_removed=True)
    repo.mark_removed(doc.document_id)
    assert repo.get(doc.document_id, include_removed=True) == first


@pytest.mark.offline
def test_mark_removed_other_tenant_raises_notfound_and_row_unchanged(repo, user_id):
    doc = repo.add(user_id, "a.pdf", tenant_id="t1")
    with pytest.raises(NotFound):
        repo.mark_removed(doc.document_id, tenant_id="t2")
    assert repo.get(doc.document_id, tenant_id="t1") == doc


@pytest.mark.offline
def test_mark_removed_deletes_page_text_keeps_the_row(repo, user_id):
    doc = repo.add(user_id, "a.pdf")
    repo.save_pages(doc.document_id, PAGES)
    repo.mark_removed(doc.document_id)
    assert repo.get_pages(doc.document_id) == ()
    assert _count("SELECT COUNT(*) FROM document_pages WHERE document_id = ?", (doc.document_id,)) == 0
    assert _count("SELECT COUNT(*) FROM documents WHERE id = ?", (doc.document_id,)) == 1


# ----------------------------------------------------------------------------- page text
@pytest.mark.offline
def test_save_pages_roundtrip_keeps_order_unicode_and_extra_keys(repo, user_id):
    doc = repo.add(user_id, "a.pdf")
    pages = [dict(p, document_name="a.pdf") for p in PAGES]
    repo.save_pages(doc.document_id, pages)
    assert [dict(p) for p in repo.get_pages(doc.document_id)] == pages


@pytest.mark.offline
def test_save_pages_keeps_a_large_page_intact(repo, user_id):
    doc = repo.add(user_id, "big.pdf")
    big = "Riga di testo con àèìòù.\n" * 60_000
    repo.save_pages(doc.document_id, [{"page_number": 1, "text": big}])
    assert repo.get_pages(doc.document_id)[0]["text"] == big


@pytest.mark.offline
def test_save_pages_replaces_previous_pages(repo, user_id):
    doc = repo.add(user_id, "a.pdf")
    repo.save_pages(doc.document_id, PAGES)
    repo.save_pages(doc.document_id, [{"page_number": 1, "text": "nuovo"}])
    assert [dict(p) for p in repo.get_pages(doc.document_id)] == [{"page_number": 1, "text": "nuovo"}]


@pytest.mark.offline
def test_save_pages_unknown_or_other_tenant_document_notfound(repo, user_id):
    doc = repo.add(user_id, "a.pdf", tenant_id="t1")
    with pytest.raises(NotFound):
        repo.save_pages("missing", PAGES, tenant_id="t1")
    with pytest.raises(NotFound):
        repo.save_pages(doc.document_id, PAGES, tenant_id="t2")
    assert repo.get_pages(doc.document_id, tenant_id="t1") == ()


@pytest.mark.offline
def test_save_pages_on_a_removed_document_notfound(repo, user_id):
    doc = repo.add(user_id, "a.pdf")
    repo.mark_removed(doc.document_id)
    with pytest.raises(NotFound):
        repo.save_pages(doc.document_id, PAGES)


@pytest.mark.offline
@pytest.mark.parametrize("pages, match", [
    ([], "pages"),
    ("testo", "pages"),
    ([{"page_number": 1}], "text"),
    ([{"page_number": 1, "text": 7}], "text"),
    ([{"text": "x"}], "page_number"),
    ([{"page_number": "1", "text": "x"}], "page_number"),
    ([{"page_number": True, "text": "x"}], "page_number"),
    ([{"page_number": 1, "text": "a"}, {"page_number": 1, "text": "b"}], "duplicate"),
    (["not a mapping"], "pages"),
    ([{"page_number": 1, "text": "x", "blob": object()}], "blob"),
    ([{"page_number": 1, "text": "x", "ratio": float("nan")}], "ratio"),
])
def test_save_pages_rejects_malformed_input_and_keeps_the_previous_pages(repo, user_id, pages, match):
    doc = repo.add(user_id, "a.pdf")
    repo.save_pages(doc.document_id, PAGES)
    with pytest.raises(ValueError, match=match):
        repo.save_pages(doc.document_id, pages)
    assert [dict(p) for p in repo.get_pages(doc.document_id)] == PAGES


@pytest.mark.offline
def test_get_pages_other_tenant_returns_nothing(repo, user_id):
    doc = repo.add(user_id, "a.pdf", tenant_id="t1")
    repo.save_pages(doc.document_id, PAGES, tenant_id="t1")
    assert repo.get_pages(doc.document_id, tenant_id="t2") == ()
    assert repo.get_pages("missing", tenant_id="t1") == ()


@pytest.mark.offline
def test_pages_match_the_documentref_shape(repo, user_id):
    doc = repo.add(user_id, "f.pdf")
    pages = [dict(p, document_name="f.pdf") for p in PAGES]
    repo.save_pages(doc.document_id, pages)
    ref = DocumentRef.from_dict("f.pdf", {"id": doc.document_id, "chunks": 2,
                                          "pages": list(repo.get_pages(doc.document_id)), "status": "Ready"})
    assert ref.to_dict()["pages"] == pages


@pytest.mark.offline
def test_pages_roundtrip_real_loader_output(repo, user_id):
    from docx import Document
    from app.rag.loader import load_document_content

    buffer = io.BytesIO()
    word = Document()
    word.add_paragraph("Certificato di formazione addetto antincendio")
    word.add_paragraph("Scadenza: 31/12/2027")
    word.save(buffer)
    buffer.seek(0)
    pages = load_document_content(buffer, "attestato.docx")
    assert pages
    for p in pages:
        p["document_name"] = "attestato.docx"          # what process_single_document stamps
    doc = repo.add(user_id, "attestato.docx")
    repo.save_pages(doc.document_id, pages)
    assert [dict(p) for p in repo.get_pages(doc.document_id)] == pages


@pytest.mark.offline
def test_a_failure_while_writing_rolls_back_to_the_previous_pages(repo, user_id):
    doc = repo.add(user_id, "a.pdf")
    repo.save_pages(doc.document_id, PAGES)
    with connection() as conn:       # make the second inserted page fail, after the old pages were deleted
        conn.executescript(
            "CREATE TRIGGER fail_page_2 BEFORE INSERT ON document_pages WHEN NEW.page_number = 2 "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END;"
        )
    with pytest.raises(sqlite3.DatabaseError, match="disk full"):
        repo.save_pages(doc.document_id, [{"page_number": 1, "text": "a"}, {"page_number": 2, "text": "b"}])
    with connection() as conn:
        conn.execute("DROP TRIGGER fail_page_2")
    assert [dict(p) for p in repo.get_pages(doc.document_id)] == PAGES
