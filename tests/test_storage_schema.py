"""`ensure_storage_tables`: new tables, additive tenant columns, backfill of pre-tenancy rows (ADR-012)."""
import sqlite3

import pytest

from app.alerts.store import ensure_alert_tables, upsert_deadline
from app.database.database import create_document, create_user, init_db
from app.storage.schema import NEW_TABLES, ensure_storage_tables


@pytest.fixture
def legacy_db(monkeypatch, tmp_path):
    """A database as it was before Prep Step 4: legacy tables only, no tenant columns."""
    path = tmp_path / "legacy.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    init_db()
    ensure_alert_tables()
    return path


def _columns(path, table):
    conn = sqlite3.connect(path)
    try:
        return {r[1]: {"notnull": r[3], "type": r[2]} for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(sql, params)]
    finally:
        conn.close()


def _deadline(deadline_id="dl-1", doc_id="doc-1"):
    upsert_deadline(deadline_id, "mod", "sch", "fld", "desc", "2027-01-31", [30, 7],
                    source_document="f.pdf", source_page=1, source_document_id=doc_id)


@pytest.mark.offline
def test_legacy_database_has_no_tenant_columns_before_migration(legacy_db):
    assert "tenant_id" not in _columns(legacy_db, "documents")
    assert "tenant_id" not in _columns(legacy_db, "deadlines")


@pytest.mark.offline
def test_ensure_adds_tenant_column_to_legacy_documents_and_deadlines(legacy_db):
    ensure_storage_tables()
    assert "tenant_id" in _columns(legacy_db, "documents")
    assert "removed_at" in _columns(legacy_db, "documents")
    assert "tenant_id" in _columns(legacy_db, "deadlines")


@pytest.mark.offline
def test_ensure_storage_tables_is_idempotent(legacy_db):
    ensure_storage_tables()
    first = _rows(legacy_db, "SELECT type, name, sql FROM sqlite_master ORDER BY name")
    ensure_storage_tables()
    assert _rows(legacy_db, "SELECT type, name, sql FROM sqlite_master ORDER BY name") == first


@pytest.mark.offline
def test_every_new_table_has_tenant_id_not_null(legacy_db):
    ensure_storage_tables()
    assert set(NEW_TABLES) == {"document_pages", "extraction_results", "extraction_records", "review_events", "jobs"}
    for table in NEW_TABLES:
        cols = _columns(legacy_db, table)
        assert "tenant_id" in cols, table
        assert cols["tenant_id"]["notnull"] == 1, table


@pytest.mark.offline
def test_ensure_backfills_rows_written_by_legacy_writers_with_the_default_tenant(legacy_db):
    user = create_user()
    doc_id = create_document(user, "fattura.pdf")
    _deadline("dl-1", doc_id)
    ensure_storage_tables()
    assert _rows(legacy_db, "SELECT id, tenant_id, removed_at FROM documents") == [
        {"id": doc_id, "tenant_id": "default", "removed_at": None}]
    assert _rows(legacy_db, "SELECT id, tenant_id, active FROM deadlines") == [
        {"id": "dl-1", "tenant_id": "default", "active": 1}]


@pytest.mark.offline
def test_backfill_uses_the_configured_default_tenant(legacy_db, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme-srl")
    create_document(create_user(), "a.pdf")
    ensure_storage_tables()
    assert {r["tenant_id"] for r in _rows(legacy_db, "SELECT tenant_id FROM documents")} == {"acme-srl"}


@pytest.mark.offline
def test_backfill_never_overwrites_an_existing_tenant(legacy_db, monkeypatch):
    create_document(create_user(), "a.pdf")
    ensure_storage_tables()
    conn = sqlite3.connect(legacy_db)
    conn.execute("UPDATE documents SET tenant_id = 'tenant-b'")
    conn.commit()
    conn.close()
    monkeypatch.setenv("DEFAULT_TENANT_ID", "other")
    ensure_storage_tables()
    assert {r["tenant_id"] for r in _rows(legacy_db, "SELECT tenant_id FROM documents")} == {"tenant-b"}


@pytest.mark.offline
def test_legacy_writers_still_work_after_migration_and_are_stamped_by_the_next_ensure(legacy_db):
    ensure_storage_tables()
    doc_id = create_document(create_user(), "late.pdf")      # legacy writer: knows nothing about tenants
    _deadline("dl-late", doc_id)
    assert _rows(legacy_db, "SELECT tenant_id FROM documents") == [{"tenant_id": None}]
    assert _rows(legacy_db, "SELECT tenant_id FROM deadlines") == [{"tenant_id": None}]
    ensure_storage_tables()
    assert _rows(legacy_db, "SELECT tenant_id FROM documents") == [{"tenant_id": "default"}]
    assert _rows(legacy_db, "SELECT tenant_id FROM deadlines") == [{"tenant_id": "default"}]


@pytest.mark.offline
@pytest.mark.parametrize("table", ["alert_recipients", "alert_log", "alert_outbox", "kpi_snapshots", "erasure_ledger", "model_usage"])
def test_ensure_creates_the_tenant_scoped_alert_tables(legacy_db, table):
    assert _columns(legacy_db, table) == {}
    ensure_storage_tables()
    assert _columns(legacy_db, table)["tenant_id"]["notnull"] == 1


@pytest.mark.offline
def test_the_erasure_ledger_is_append_only_and_refuses_an_unknown_kind(legacy_db):
    ensure_storage_tables()
    insert = ("INSERT INTO erasure_ledger (id, tenant_id, subject_kind, alias, requested_by, erased_at, counts_json) "
              "VALUES (?, 't', ?, 'erased:x', 'admin', '2026-12-11T00:00:00.000000+00:00', '{}')")
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute(insert, ("1", "user"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("2", "document"))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE erasure_ledger SET alias = 'y'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM erasure_ledger")
    finally:
        conn.close()


@pytest.mark.offline
def test_the_delivery_table_refuses_a_second_row_per_key_and_an_unknown_state(legacy_db):
    ensure_storage_tables()
    insert = ("INSERT INTO alert_outbox (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, "
              "status, created_at, updated_at) VALUES (?, 't', 'dl', '2027-01-31', ?, 'email', 'a@b.it', ?, 'x', 'x')")
    conn = sqlite3.connect(legacy_db)
    try:
        conn.execute(insert, ("1", 7, "pending"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("2", 7, "failed"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("3", 30, "queued"))
    finally:
        conn.close()


@pytest.mark.offline
@pytest.mark.parametrize("table", ["users"])
def test_other_legacy_tables_get_no_tenant_column_yet(legacy_db, table):
    ensure_storage_tables()
    assert "tenant_id" not in _columns(legacy_db, table)


@pytest.mark.offline
def test_ensure_without_base_tables_raises_naming_the_missing_table(monkeypatch, tmp_path):
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "empty.db"))
    with pytest.raises(RuntimeError, match="documents"):
        ensure_storage_tables()


@pytest.mark.offline
def test_ensure_without_alert_tables_raises_naming_deadlines(monkeypatch, tmp_path):
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "half.db"))
    init_db()                                                 # documents exist, deadlines do not
    with pytest.raises(RuntimeError, match="deadlines"):
        ensure_storage_tables()


@pytest.mark.offline
def test_the_isolated_database_fixture_is_already_migrated(isolated_database):
    assert "tenant_id" in _columns(isolated_database, "documents")
    assert "tenant_id" in _columns(isolated_database, "deadlines")
    for table in NEW_TABLES:
        assert "tenant_id" in _columns(isolated_database, table)
