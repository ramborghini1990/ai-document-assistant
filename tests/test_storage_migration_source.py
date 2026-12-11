"""SQLite -> PostgreSQL migration, source side (ADR 0005): a read-only, exact snapshot of the SQLite file."""
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.alerts.store import ensure_alert_tables
from app.database.database import create_user, init_db
from app.domain.alerts import AlertKey
from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.storage import migration_plan as mp
from app.storage.errors import MigrationError
from app.storage.factory import build_sqlite_repositories
from app.storage.protocols import ReviewEdit
from app.storage.sqlite_migration import read_source

NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)


def seed(filename="a.pdf"):
    """One document with every field status, through the real repositories."""
    repos = build_sqlite_repositories(lambda: NOW)
    user = create_user()
    doc = repos.documents.add(user, filename, tenant_id="a").document_id
    repos.documents.save_pages(doc, [{"page_number": 1, "text": "città\x00fine", "ocr": True}], tenant_id="a")
    fields = {s.value.lower(): FieldValue("x", "x", s) for s in FieldStatus}
    record = Record(filename, 1, fields, source_document_id=doc, record_key="p1-r1")
    repos.extractions.save_result(doc, ExtractionResult("schema_x", "module_x", (record,)), tenant_id="a")
    repos.reviews.record_edits(doc, [ReviewEdit("schema_x", "edited", FieldValue("y", "y", FieldStatus.EDITED))],
                               reviewer_id="auditor", tenant_id="a")
    return repos, user, doc


def query(path, sql):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


@pytest.mark.offline
def test_every_migrated_table_is_read_and_the_plan_accepts_it(isolated_database):
    repos, user, _ = seed()
    repos.deadlines.upsert("dl-1", "module_x", "schema_x", "campo", "d", "2027-01-31", [7], tenant_id="a")
    repos.jobs.create("k", user, {"x": 1}, tenant_id="a")
    repos.profiles.save("Azienda", tenant_id="a")
    conversation = repos.conversations.create(user, tenant_id="a").conversation_id
    repos.conversations.add_messages(conversation, [("user", "domanda")], tenant_id="a")
    repos.recipients.add("email", "a@b.it", tenant_id="a")
    repos.alert_log.record("dl-1", "2027-01-31", 7, "email", "a@b.it", "sent", tenant_id="a")
    repos.outbox.enqueue([AlertKey("dl-1", "2027-01-31", 30, "email", "a@b.it")], tenant_id="a")
    repos.kpis.record("2026-11-30", active=1, overdue=0, due_soon=0, tenant_id="a")
    repos.usage.reserve("2026-11", "extraction", 4, limit=None, tenant_id="a")
    stranger = create_user()                       # one erased user: leaves a ledger row and no other row behind
    repos.conversations.create(stranger, tenant_id="a")
    repos.privacy.erase_user(stranger, alias_for=lambda ledger_id: "erased:" + ledger_id, requested_by="admin",
                             tenant_id="a")
    found = read_source(isolated_database)
    assert set(found) == {t.name for t in mp.TABLES}
    assert all(found[t.name] for t in mp.TABLES)
    assert mp.build_plan(found, "default").problems == ()


@pytest.mark.offline
def test_the_source_is_opened_read_only_and_left_unchanged(isolated_database, monkeypatch):
    seed()
    before = Path(isolated_database).read_bytes()
    opened = []
    real = sqlite3.connect

    def spy(target, *args, **kwargs):
        opened.append((str(target), kwargs.get("uri")))
        return real(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    read_source(isolated_database)
    assert len(opened) == 1 and opened[0][0].endswith("?mode=ro") and opened[0][1] is True
    assert Path(isolated_database).read_bytes() == before


@pytest.mark.offline
def test_a_missing_source_file_is_an_error_and_is_not_created(tmp_path):
    path = tmp_path / "nope.db"
    with pytest.raises(MigrationError, match="not found"):
        read_source(str(path))
    assert not path.exists()


@pytest.mark.offline
def test_a_file_that_is_no_database_is_refused(tmp_path):
    path = tmp_path / "junk.db"
    path.write_bytes(b"not a database, just some text long enough to be read as a header" * 4)
    with pytest.raises(MigrationError, match="cannot read"):
        read_source(str(path))


@pytest.mark.offline
def test_a_source_without_the_storage_tables_is_refused(monkeypatch, tmp_path):
    path = tmp_path / "legacy.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    init_db()
    ensure_alert_tables()
    with pytest.raises(MigrationError, match="ensure_schema"):
        read_source(str(path))


@pytest.mark.offline
def test_a_path_with_spaces_and_uri_characters_is_read(isolated_database, tmp_path):
    seed()
    odd = tmp_path / "dir with space" / "db#1%20.db"
    odd.parent.mkdir()
    odd.write_bytes(Path(isolated_database).read_bytes())
    assert read_source(str(odd))["documents"]


@pytest.mark.offline
def test_json_text_and_timestamps_are_read_byte_for_byte(isolated_database):
    seed()
    found = read_source(isolated_database)
    ((stored, uploaded),) = query(isolated_database,
                                  "SELECT r.record_json, d.uploaded_at FROM extraction_records r "
                                  "JOIN documents d ON d.id = r.document_id")
    assert found["extraction_records"][0]["record_json"] == stored
    assert found["documents"][0]["uploaded_at"] == uploaded == "2026-12-03T10:00:00.000000+00:00"
    ((created,),) = query(isolated_database, "SELECT created_at FROM users")
    assert found["users"][0]["created_at"] == created
    assert found["document_pages"][0]["text"] == "città\x00fine"


@pytest.mark.offline
def test_all_five_field_statuses_survive_the_read(isolated_database):
    seed()
    (row,) = read_source(isolated_database)["extraction_records"]
    assert {f["status"] for f in json.loads(row["record_json"])["fields"].values()} == {s.value for s in FieldStatus}


@pytest.mark.offline
def test_removed_documents_and_their_review_events_are_included(isolated_database):
    repos, _, doc = seed()
    repos.documents.mark_removed(doc, tenant_id="a")
    found = read_source(isolated_database)
    assert found["documents"][0]["removed_at"] and len(found["review_events"]) == 1
    assert found["document_pages"] == [] and found["extraction_records"] == []


@pytest.mark.offline
def test_rows_come_in_insertion_order(isolated_database):
    repos, user, _ = seed("z.pdf")
    for name in ("m.pdf", "a.pdf"):                         # same timestamp: only the insertion order separates them
        repos.documents.add(user, name, tenant_id="a")
    assert [d["filename"] for d in read_source(isolated_database)["documents"]] == ["z.pdf", "m.pdf", "a.pdf"]


@pytest.mark.offline
def test_legacy_tables_are_not_read(isolated_database):
    seed()
    conn = sqlite3.connect(isolated_database)
    conn.execute("CREATE TABLE alert_recipients_legacy (id TEXT, channel TEXT, address TEXT, active INTEGER)")
    conn.execute("INSERT INTO alert_recipients_legacy VALUES ('r1', 'email', 'vecchio@b.it', 1)")
    conn.commit()
    conn.close()
    found = read_source(isolated_database)
    assert found["alert_recipients"] == [] and not [name for name in found if name.endswith("_legacy")]


@pytest.mark.offline
def test_rows_without_a_tenant_are_read_as_they_are(isolated_database):
    from app.database.database import create_document

    create_document(create_user(), "legacy.pdf")            # a legacy writer: no tenant until the next schema run
    found = read_source(isolated_database)
    assert found["documents"][0]["tenant_id"] is None
    assert query(isolated_database, "SELECT tenant_id FROM documents") == [(None,)]
