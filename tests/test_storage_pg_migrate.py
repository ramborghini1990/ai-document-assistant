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


#: The statement that binds a transaction to a tenant (ADR 0010). The double records it apart from the SQL under test.
BIND = "SELECT set_config(%s, %s, true)"


class Db:
    def __init__(self, answer=None):
        self.calls = []
        self.log = []                                      # bindings and statements, in order
        self.answer = answer or (lambda query, params: [{"stored": 1}])

    def execute(self, query, params=()):
        self.log.append((query, tuple(params)))
        if query == BIND:
            return Cursor([])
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
    pg_migrate.PostgresMigrationTarget(db).insert(table, row(table, tenant_id="a", text="", content="", active=True))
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
    pg_migrate.PostgresMigrationTarget(db).insert("document_pages", row("document_pages", tenant_id="a", text="città\x00"))
    assert "città\x00".encode("utf-8") in db.calls[0][1]


@pytest.mark.offline
def test_message_content_is_written_and_read_as_utf8_bytes():
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert("messages", row("messages", tenant_id="a", content="città\x00"))
    assert "città\x00".encode("utf-8") in db.calls[0][1]
    reader = Db(lambda query, params: [{"id": "m", "content_utf8": memoryview("è\x00".encode("utf-8"))}])
    assert pg_migrate.PostgresMigrationTarget(reader).fetch("messages", mp.Lookup(ids=("m",), tenants=("a",))) == [
        {"id": "m", "content": "è\x00"}]


@pytest.mark.offline
def test_active_is_written_as_a_boolean():
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert("deadlines", row("deadlines", tenant_id="a", active=False))
    assert any(p is False for p in db.calls[0][1])


@pytest.mark.offline
def test_an_insert_that_returns_no_row_aborts():
    target = pg_migrate.PostgresMigrationTarget(Db(lambda query, params: []))
    with pytest.raises(MigrationError, match="documents"):
        target.insert("documents", row("documents", tenant_id="a", filename="secret.pdf"))


@pytest.mark.offline
def test_fetched_pages_come_back_in_the_portable_shape():
    stored = {"tenant_id": "a", "document_id": "d", "page_index": 0, "page_number": 1,
              "text_utf8": memoryview("è\x00".encode("utf-8")), "extra_json": "{}"}
    db = Db(lambda query, params: [stored])
    (found,) = pg_migrate.PostgresMigrationTarget(db).fetch("document_pages", mp.Lookup(document_ids=("d",), tenants=("a",)))
    assert found == {"tenant_id": "a", "document_id": "d", "page_index": 0, "page_number": 1, "text": "è\x00",
                     "extra_json": "{}"}


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_reads_use_parameters_and_select_every_column(table):
    db = Db(lambda query, params: [])
    pg_migrate.PostgresMigrationTarget(db).fetch(
        table, mp.Lookup(ids=("i",), document_ids=("d",), scope=("s",), tenants=("a",)))
    ((query, params),) = db.calls
    assert query.startswith("SELECT ") and query.count("%s") == len(params) >= 1
    selected = query[len("SELECT "):].split(" FROM ")[0]
    for column in mp.SPECS[table].columns:
        assert re.search(rf"\b{column.name}(_utf8)?\b", selected), column.name


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_an_empty_lookup_reads_nothing(table):
    db = Db()
    assert pg_migrate.PostgresMigrationTarget(db).fetch(table, mp.Lookup(tenants=("a",))) == []
    assert db.log == []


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


# ----------------------------------------------------------------------------- row-level security (ADR 0010)
@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_each_insert_binds_the_row_tenant_first(table):
    db = Db()
    pg_migrate.PostgresMigrationTarget(db).insert(table, row(table, tenant_id="b", text="", content="", active=True))
    assert db.log[0] == (BIND, ("app.tenant_id", "b")) and db.log[1][0].startswith(f"INSERT INTO {table} (")
    assert len(db.log) == 2


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_a_fetch_reads_once_per_source_tenant(table):
    db = Db(lambda query, params: [])
    pg_migrate.PostgresMigrationTarget(db).fetch(
        table, mp.Lookup(ids=("i",), document_ids=("d",), scope=("s",), tenants=("a", "b")))
    assert [params[1] for query, params in db.log if query == BIND] == ["a", "b"]
    assert [query == BIND for query, _ in db.log] == [True, False, True, False]
    for (query, params), tenant in zip(db.calls, ("a", "b")):
        assert query.endswith(") AND tenant_id = %s") and params[-1] == tenant       # also where no policy applies


@pytest.mark.offline
def test_a_lookup_without_tenants_reads_nothing():
    db = Db()
    assert pg_migrate.PostgresMigrationTarget(db).fetch("documents", mp.Lookup(ids=("i",))) == []
    assert db.log == []
