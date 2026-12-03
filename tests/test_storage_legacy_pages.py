"""`ensure_storage_tables`: upgrade of the pre-repository `document_pages` table
(`document_id, page_number, text, is_scanned`) to the current one, and removal of the retained legacy rows."""
import json
import sqlite3

import pytest

from app.alerts.store import ensure_alert_tables
from app.database.database import create_document, create_user, init_db
from app.storage import prepare
from app.storage.errors import NotFound
from app.storage.schema import ensure_storage_tables
from app.storage.sqlite_documents import SqliteDocumentRepository
from app.storage.sqlite_migration import read_source

LEGACY_DDL = """
CREATE TABLE document_pages (
    document_id TEXT NOT NULL,
    page_number INTEGER NOT NULL,
    text TEXT,
    is_scanned INTEGER DEFAULT 0,
    PRIMARY KEY (document_id, page_number)
)
"""
SECRET = "Mario Rossi codice fiscale RSSMRA80A01H501U"


def _execute(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _tables(path):
    return {r["name"] for r in _rows(path, "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _columns(path, table):
    return [r["name"] for r in _rows(path, f"PRAGMA table_info({table})")]


def _page(path, document_id, number, text="testo", scanned=0):
    _execute(path, "INSERT INTO document_pages (document_id, page_number, text, is_scanned) VALUES (?, ?, ?, ?)",
             (document_id, number, text, scanned))


def _document(filename="a.pdf"):
    return create_document(create_user(), filename)


def _add_document_columns(path):
    _execute(path, "ALTER TABLE documents ADD COLUMN tenant_id TEXT")
    _execute(path, "ALTER TABLE documents ADD COLUMN removed_at TEXT")


def _pages_state(path):
    """The page tables exactly as they are: definition and rows."""
    found = _rows(path, "SELECT name, sql FROM sqlite_master WHERE name LIKE 'document_pages%' ORDER BY name")
    return found, {r["name"]: _rows(path, f"SELECT * FROM {r['name']} ORDER BY rowid") for r in found}


def _assert_refused(path, match):
    before = _pages_state(path)
    with pytest.raises(RuntimeError, match=match) as caught:
        ensure_storage_tables()
    assert _pages_state(path) == before
    return str(caught.value)


@pytest.fixture
def legacy_pages_db(monkeypatch, tmp_path):
    """The legacy base tables plus the old `document_pages` table, before any storage migration."""
    path = tmp_path / "legacy_pages.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    init_db()
    ensure_alert_tables()
    _execute(path, LEGACY_DDL)
    return path


# ----------------------------------------------------------------------------- upgrade
@pytest.mark.offline
def test_legacy_pages_table_is_renamed_and_current_table_created(legacy_pages_db):
    _page(legacy_pages_db, _document(), 1)
    ensure_storage_tables()
    assert "document_pages_legacy" in _tables(legacy_pages_db)
    assert _columns(legacy_pages_db, "document_pages") == [
        "tenant_id", "document_id", "page_index", "page_number", "text", "extra_json"]


@pytest.mark.offline
def test_legacy_rows_are_kept_unchanged_in_document_pages_legacy(legacy_pages_db):
    doc = _document()
    _page(legacy_pages_db, doc, 2, "due", 1)
    _page(legacy_pages_db, doc, 1, "uno", 0)
    before = _rows(legacy_pages_db, "SELECT * FROM document_pages ORDER BY rowid")
    ensure_storage_tables()
    assert _rows(legacy_pages_db, "SELECT * FROM document_pages_legacy ORDER BY rowid") == before


@pytest.mark.offline
def test_pages_inherit_the_tenant_of_their_document(legacy_pages_db):
    _add_document_columns(legacy_pages_db)
    first, second = _document("a.pdf"), _document("b.pdf")
    _execute(legacy_pages_db, "UPDATE documents SET tenant_id = 'tenant-a' WHERE id = ?", (first,))
    _execute(legacy_pages_db, "UPDATE documents SET tenant_id = 'tenant-b' WHERE id = ?", (second,))
    _page(legacy_pages_db, first, 1)
    _page(legacy_pages_db, second, 1)
    ensure_storage_tables()
    found = _rows(legacy_pages_db, "SELECT document_id, tenant_id FROM document_pages")
    assert {r["document_id"]: r["tenant_id"] for r in found} == {first: "tenant-a", second: "tenant-b"}


@pytest.mark.offline
def test_unstamped_document_gets_the_configured_default_tenant_before_pages_are_copied(legacy_pages_db, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme-srl")
    _page(legacy_pages_db, _document(), 1)
    ensure_storage_tables()
    assert _rows(legacy_pages_db, "SELECT tenant_id FROM document_pages") == [{"tenant_id": "acme-srl"}]


@pytest.mark.offline
def test_page_index_follows_page_number_order_within_each_document(legacy_pages_db):
    first, second = _document("a.pdf"), _document("b.pdf")
    for number in (7, 2, 5):
        _page(legacy_pages_db, first, number)
    _page(legacy_pages_db, second, 3)
    ensure_storage_tables()
    sql = "SELECT page_index, page_number FROM document_pages WHERE document_id = ? ORDER BY page_index"
    assert [(r["page_index"], r["page_number"]) for r in _rows(legacy_pages_db, sql, (first,))] == [
        (0, 2), (1, 5), (2, 7)]
    assert [(r["page_index"], r["page_number"]) for r in _rows(legacy_pages_db, sql, (second,))] == [(0, 3)]


@pytest.mark.offline
def test_is_scanned_is_preserved_as_boolean_in_extra_json(legacy_pages_db):
    doc = _document()
    _page(legacy_pages_db, doc, 1, scanned=0)
    _page(legacy_pages_db, doc, 2, scanned=1)
    ensure_storage_tables()
    found = _rows(legacy_pages_db, "SELECT extra_json FROM document_pages ORDER BY page_index")
    assert [json.loads(r["extra_json"]) for r in found] == [{"is_scanned": False}, {"is_scanned": True}]


@pytest.mark.offline
def test_null_is_scanned_leaves_the_key_out(legacy_pages_db):
    _page(legacy_pages_db, _document(), 1, scanned=None)
    ensure_storage_tables()
    assert _rows(legacy_pages_db, "SELECT extra_json FROM document_pages") == [{"extra_json": "{}"}]


@pytest.mark.offline
def test_page_text_is_copied_unchanged(legacy_pages_db):
    text = "  perché \u0000 € 𝔘 \r\n qualità  "
    doc = _document()
    _page(legacy_pages_db, doc, 1, text)
    _page(legacy_pages_db, doc, 2, "")
    ensure_storage_tables()
    found = _rows(legacy_pages_db, "SELECT text FROM document_pages ORDER BY page_index")
    assert [r["text"] for r in found] == [text, ""]


@pytest.mark.offline
def test_upgraded_pages_are_readable_and_writable_through_the_repository(legacy_pages_db):
    doc = _document()
    _page(legacy_pages_db, doc, 1, "uno", 1)
    ensure_storage_tables()
    repository = SqliteDocumentRepository()
    assert [dict(p) for p in repository.get_pages(doc)] == [{"page_number": 1, "text": "uno", "is_scanned": True}]
    repository.save_pages(doc, [{"page_number": 1, "text": "nuovo"}])
    assert [dict(p) for p in repository.get_pages(doc)] == [{"page_number": 1, "text": "nuovo"}]


@pytest.mark.offline
def test_upgraded_database_passes_the_migration_source_shape_check(legacy_pages_db):
    _page(legacy_pages_db, _document(), 1)
    ensure_storage_tables()
    assert len(read_source(str(legacy_pages_db))["document_pages"]) == 1


@pytest.mark.offline
def test_second_run_changes_nothing(legacy_pages_db):
    _page(legacy_pages_db, _document(), 1)
    ensure_storage_tables()
    first = _pages_state(legacy_pages_db)
    ensure_storage_tables()
    assert _pages_state(legacy_pages_db) == first


@pytest.mark.offline
def test_empty_legacy_table_is_upgraded(legacy_pages_db):
    ensure_storage_tables()
    assert "page_index" in _columns(legacy_pages_db, "document_pages")
    assert _rows(legacy_pages_db, "SELECT * FROM document_pages") == []


@pytest.mark.offline
def test_fresh_database_gets_no_legacy_table(isolated_database):
    ensure_storage_tables()
    assert "document_pages_legacy" not in _tables(isolated_database)


# ----------------------------------------------------------------------------- refusals: nothing changes
@pytest.mark.offline
def test_orphan_page_blocks_the_upgrade(legacy_pages_db):
    _page(legacy_pages_db, _document(), 1)
    _page(legacy_pages_db, "no-such-document", 1)
    assert "no-such-document" in _assert_refused(legacy_pages_db, "no document")


@pytest.mark.offline
def test_blank_document_tenant_blocks_the_upgrade(legacy_pages_db):
    _add_document_columns(legacy_pages_db)
    doc = _document()
    _execute(legacy_pages_db, "UPDATE documents SET tenant_id = '  '")
    _page(legacy_pages_db, doc, 1)
    _assert_refused(legacy_pages_db, "no tenant")


@pytest.mark.offline
@pytest.mark.parametrize("text", [None, b"\x00\x01"])
def test_null_or_non_text_page_blocks_the_upgrade(legacy_pages_db, text):
    _page(legacy_pages_db, _document(), 1, text)
    _assert_refused(legacy_pages_db, "text must be a str")


@pytest.mark.offline
@pytest.mark.parametrize("number", ["uno", 1.5])
def test_non_integer_page_number_blocks_the_upgrade(legacy_pages_db, number):
    _page(legacy_pages_db, _document(), number)
    _assert_refused(legacy_pages_db, "page_number must be an int")


@pytest.mark.offline
@pytest.mark.parametrize("scanned", [2, "yes", 0.5])
def test_unexpected_is_scanned_value_blocks_the_upgrade(legacy_pages_db, scanned):
    _page(legacy_pages_db, _document(), 1, scanned=scanned)
    _assert_refused(legacy_pages_db, "is_scanned")


@pytest.mark.offline
def test_undecodable_page_text_blocks_the_upgrade_without_quoting_it(legacy_pages_db):
    doc = _document()
    _execute(legacy_pages_db, "INSERT INTO document_pages (document_id, page_number, text) "
                              "VALUES (?, 1, CAST(? AS TEXT))", (doc, b"segreto \xff"))
    assert "segreto" not in _assert_refused_without_reading(legacy_pages_db, "cannot be read")


def _assert_refused_without_reading(path, match):
    """Like `_assert_refused`, for a table whose text cannot be decoded: only the definitions are compared."""
    sql = "SELECT name, sql FROM sqlite_master WHERE name LIKE 'document_pages%' ORDER BY name"
    before = _rows(path, sql)
    with pytest.raises(RuntimeError, match=match) as caught:
        ensure_storage_tables()
    assert _rows(path, sql) == before
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    return str(caught.value)


@pytest.mark.offline
def test_unknown_pages_layout_is_refused(legacy_pages_db):
    _execute(legacy_pages_db, "ALTER TABLE document_pages ADD COLUMN language TEXT")
    _assert_refused(legacy_pages_db, "unknown layout")


@pytest.mark.offline
def test_existing_legacy_table_is_never_overwritten(legacy_pages_db):
    _execute(legacy_pages_db, "CREATE TABLE document_pages_legacy (kept TEXT)")
    _execute(legacy_pages_db, "INSERT INTO document_pages_legacy VALUES ('x')")
    _page(legacy_pages_db, _document(), 1)
    _assert_refused(legacy_pages_db, "already exists")


@pytest.mark.offline
def test_failure_during_the_copy_rolls_back_the_rename(legacy_pages_db, monkeypatch):
    _page(legacy_pages_db, _document("a.pdf"), 1)
    _page(legacy_pages_db, _document("b.pdf"), 1)
    real, calls = prepare.pages, []

    def failing(value):
        calls.append(value)
        if len(calls) == 2:
            raise OSError("disk gone")
        return real(value)

    monkeypatch.setattr(prepare, "pages", failing)
    before = _pages_state(legacy_pages_db)
    with pytest.raises(OSError):
        ensure_storage_tables()
    assert _pages_state(legacy_pages_db) == before


@pytest.mark.offline
def test_error_message_does_not_quote_page_text(legacy_pages_db):
    _page(legacy_pages_db, _document(), 1, SECRET, scanned=5)
    assert SECRET not in _assert_refused(legacy_pages_db, "is_scanned")


# ----------------------------------------------------------------------------- removal
@pytest.mark.offline
def test_pages_of_removed_documents_are_not_copied_and_are_evicted_from_the_legacy_table(legacy_pages_db):
    _add_document_columns(legacy_pages_db)
    kept, removed = _document("a.pdf"), _document("b.pdf")
    _execute(legacy_pages_db, "UPDATE documents SET removed_at = '2026-01-01T00:00:00+00:00' WHERE id = ?",
             (removed,))
    _page(legacy_pages_db, kept, 1)
    _page(legacy_pages_db, removed, 1, SECRET)
    ensure_storage_tables()
    for table in ("document_pages", "document_pages_legacy"):
        assert [r["document_id"] for r in _rows(legacy_pages_db, f"SELECT document_id FROM {table}")] == [kept]


@pytest.mark.offline
def test_removing_a_document_also_deletes_its_legacy_pages(legacy_pages_db):
    first, second = _document("a.pdf"), _document("b.pdf")
    _page(legacy_pages_db, first, 1, SECRET)
    _page(legacy_pages_db, second, 1)
    ensure_storage_tables()
    SqliteDocumentRepository().mark_removed(first)
    for table in ("document_pages", "document_pages_legacy"):
        assert [r["document_id"] for r in _rows(legacy_pages_db, f"SELECT document_id FROM {table}")] == [second]


@pytest.mark.offline
def test_another_tenant_cannot_delete_legacy_pages(legacy_pages_db):
    doc = _document()
    _page(legacy_pages_db, doc, 1)
    ensure_storage_tables()
    with pytest.raises(NotFound):
        SqliteDocumentRepository().mark_removed(doc, tenant_id="tenant-b")
    assert len(_rows(legacy_pages_db, "SELECT * FROM document_pages_legacy")) == 1


@pytest.mark.offline
def test_removal_works_without_a_legacy_table(isolated_database):
    repository = SqliteDocumentRepository()
    doc = repository.add(create_user(), "a.pdf").document_id
    repository.mark_removed(doc)
    assert repository.get(doc) is None
