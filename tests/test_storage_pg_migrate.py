"""SQLite -> PostgreSQL migration, target side (ADR 0005), offline: statement shape and conversions with doubles.
Real server behaviour is proved by `tests/storage_contract/test_live_migration.py`."""
import re

import pytest

from app.storage import migration_plan as mp
from app.storage import pg_migrate
from app.storage.errors import MigrationError


class Cursor:
    def __init__(self, rows):
        self._rows = rows

    rowcount = 0

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class Db:
    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or (lambda query, params: [{"stored": 1}])

    def execute(self, query, params=()):
        self.calls.append((query, tuple(params)))
        return Cursor(self.answer(query, params))

    def executemany(self, query, rows):
        raise AssertionError("each insert must be checked on its own")


def row(table, **values):
    return {**{c.name: None for c in mp.SPECS[table].columns}, **values}


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_inserts_never_update_or_delete(table):
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert(table, row(table, text="", content="", active=True))
    ((query, params),) = db.calls
    assert query.startswith(f"INSERT INTO {table} (") and "ON CONFLICT DO NOTHING RETURNING" in query
    assert not re.search(r"\b(UPDATE|DELETE|TRUNCATE)\b", query)
    assert query.count("%s") == len(params) == len(mp.SPECS[table].columns)


@pytest.mark.offline
def test_seq_is_never_written():
    assert not any(re.search(r"\bseq\b", query) for query in pg_migrate.INSERTS.values())


@pytest.mark.offline
def test_the_values_are_passed_in_the_order_of_the_columns():
    for table, query in pg_migrate.INSERTS.items():
        listed = [c.strip() for c in query.split("(", 1)[1].split(")", 1)[0].split(",")]
        stored = dict([mp.BYTEA_COLUMNS[table]]) if table in mp.BYTEA_COLUMNS else {}
        expected = [stored.get(c.name, c.name) for c in mp.SPECS[table].columns]
        assert listed == expected, table


@pytest.mark.offline
def test_page_text_is_written_as_utf8_bytes():
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert("document_pages", row("document_pages", text="città\x00"))
    assert "città\x00".encode("utf-8") in db.calls[0][1]


@pytest.mark.offline
def test_message_content_is_written_and_read_as_utf8_bytes():
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert("messages", row("messages", content="città\x00"))
    assert "città\x00".encode("utf-8") in db.calls[0][1]
    reader = Db(lambda query, params: [{"id": "m", "content_utf8": memoryview("è\x00".encode("utf-8"))}])
    assert pg_migrate.PostgresMigrationTarget(reader).fetch("messages", mp.Lookup(ids=("m",))) == [
        {"id": "m", "content": "è\x00"}]


@pytest.mark.offline
def test_active_is_written_as_a_boolean():
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert("deadlines", row("deadlines", active=False))
    assert any(p is False for p in db.calls[0][1])


@pytest.mark.offline
def test_an_insert_that_returns_no_row_aborts():
    target = pg_migrate.PostgresMigrationTarget(Db(lambda query, params: []))
    with pytest.raises(MigrationError, match="documents"):
        target.insert("documents", row("documents", filename="secret.pdf"))


@pytest.mark.offline
def test_fetched_pages_come_back_in_the_portable_shape():
    stored = {"tenant_id": "a", "document_id": "d", "page_index": 0, "page_number": 1,
              "text_utf8": memoryview("è\x00".encode("utf-8")), "extra_json": "{}"}
    db = Db(lambda query, params: [stored])
    (found,) = pg_migrate.PostgresMigrationTarget(db).fetch("document_pages", mp.Lookup(document_ids=("d",)))
    assert found == {"tenant_id": "a", "document_id": "d", "page_index": 0, "page_number": 1, "text": "è\x00",
                     "extra_json": "{}"}


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_reads_use_parameters_and_select_every_column(table):
    db = Db(lambda query, params: [])
    pg_migrate.PostgresMigrationTarget(db).fetch(table, mp.Lookup(ids=("i",), document_ids=("d",), scope=("s",)))
    ((query, params),) = db.calls
    assert query.startswith("SELECT ") and query.count("%s") == len(params) >= 1
    selected = query[len("SELECT "):].split(" FROM ")[0]
    for column in mp.SPECS[table].columns:
        assert re.search(rf"\b{column.name}(_utf8)?\b", selected), column.name


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_an_empty_lookup_reads_nothing(table):
    db = Db()
    assert pg_migrate.PostgresMigrationTarget(db).fetch(table, mp.Lookup()) == []
    assert db.calls == []


@pytest.mark.offline
def test_read_only_and_lock_statements():
    db = Db()
    target = pg_migrate.PostgresMigrationTarget(db)
    target.set_read_only()
    target.lock()
    assert db.calls[0] == ("SET TRANSACTION READ ONLY", ())
    assert "pg_advisory_xact_lock" in db.calls[1][0]


@pytest.mark.offline
def test_only_existing_tables_are_reported_present():
    db = Db(lambda query, params: [{"found": "users" if params[0] == "users" else None}])
    assert pg_migrate.PostgresMigrationTarget(db).present_tables() == {"users"}
