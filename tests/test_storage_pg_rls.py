"""PostgreSQL row-level security (ADR 0010), offline: how a transaction is bound to its tenant, the DDL checked as text
and the role guard. What the server really enforces is proved by `tests/storage_contract/test_live_rls.py`."""
import ast
import re
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.storage import pg_connection, pg_schema
from app.storage.errors import StorageError
from app.storage.pg_deadlines import PostgresDeadlineRepository
from app.storage.pg_tenants import PostgresTenantDirectory

ROOT = Path(__file__).resolve().parent.parent
PG_FILES = sorted((ROOT / "app" / "storage").glob("pg_*.py"))


class Session:
    def __init__(self):
        self.statements = []

    def execute(self, query, params=()):
        self.statements.append((query, tuple(params)))

    def executemany(self, query, rows):
        self.statements.append((query, tuple(rows)))


def _connect(session, opened):
    @contextmanager
    def connect():
        opened.append(1)
        yield session

    return connect


def _strings(path):
    return [node.value for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
            if isinstance(node, ast.Constant) and isinstance(node.value, str)]


# ----------------------------------------------------------------------------- binding a transaction to its tenant
@pytest.mark.offline
def test_the_session_tenant_is_transaction_local_and_parameterised():
    session, opened = Session(), []
    with pg_connection.tenant_session(_connect(session, opened), "acme'; --") as db:
        db.execute("SELECT 1")
    assert opened == [1]
    assert session.statements == [("SELECT set_config(%s, %s, true)", ("app.tenant_id", "acme'; --")),
                                  ("SELECT 1", ())]


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "   ", None, 7])
def test_a_blank_tenant_is_never_bound(bad):
    """No default here: a caller that lost its tenant is a bug, not the default tenant."""
    opened = []
    with pytest.raises(ValueError, match="tenant"):
        with pg_connection.tenant_session(_connect(Session(), opened), bad):
            pass
    assert opened == []


@pytest.mark.offline
def test_no_pg_module_sets_a_session_wide_tenant():
    """A setting that outlived its transaction would travel with a pooled connection to the next tenant."""
    for path in PG_FILES:
        for text in _strings(path):
            assert not re.search(r"^\s*SET\s+(SESSION\s+)?app\.", text, re.IGNORECASE), f"{path.name}: {text!r}"
            if "set_config(" in text:
                assert path.name == "pg_connection.py" and text.endswith("true)"), f"{path.name}: {text!r}"


# ----------------------------------------------------------------------------- the one cross-tenant read
def _callers(name):
    """`(file, function)` of every call of `name` in `app/`."""
    found = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(function, ast.FunctionDef):
                found += [(path.name, function.name) for node in ast.walk(function) if isinstance(node, ast.Call)
                          and getattr(node.func, "id", getattr(node.func, "attr", None)) == name]
    return found


@pytest.mark.offline
def test_only_the_count_and_the_tenant_list_set_the_cross_tenant_flag():
    assert _callers("allow_cross_tenant_count") == [("pg_deadlines.py", "count_active_other_tenants"),
                                                    ("pg_tenants.py", "tenants_with_active_deadlines")]


@pytest.mark.offline
def test_the_tenant_list_reads_ids_only_and_binds_no_tenant():
    class Listing(Session):
        def execute(self, query, params=()):
            super().execute(query, params)

            class Cursor:
                def fetchall(self):
                    return [{"tenant_id": "b"}, {"tenant_id": " "}, {"tenant_id": "a"}]

            return Cursor()

    session = Listing()
    assert PostgresTenantDirectory(_connect(session, [])).tenants_with_active_deadlines() == ["a", "b"]
    (flag, query) = session.statements
    assert flag == ("SELECT set_config(%s, %s, true)", ("app.count_all_tenants", "on"))
    assert query == ("SELECT DISTINCT tenant_id FROM deadlines WHERE active", ())


@pytest.mark.offline
def test_the_count_flag_is_set_inside_the_transaction_that_counts():
    class Counting(Session):
        def execute(self, query, params=()):
            super().execute(query, params)

            class Cursor:
                def fetchone(self):
                    return {"total": 3}

            return Cursor()

    session, opened = Counting(), []
    repository = PostgresDeadlineRepository(_connect(session, opened))
    assert repository.count_active_other_tenants(tenant_id="t") == 3
    assert opened == [1]
    bound, flag, (query, params) = session.statements
    assert bound[1] == ("app.tenant_id", "t") and flag == ("SELECT set_config(%s, %s, true)",
                                                           ("app.count_all_tenants", "on"))
    assert query.startswith("SELECT COUNT(*)") and params == ("t",)


# ----------------------------------------------------------------------------- the DDL
CREATED = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", "\n".join(pg_schema.STATEMENTS))
OWN_ROWS = "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"


def _blocks(table):
    """The `DO` blocks that change the row security of `table`, with the whitespace collapsed."""
    return [" ".join(s.split()) for s in pg_schema.STATEMENTS
            if s.startswith("DO $$") and f"'{table}'::regclass" in s]


@pytest.mark.offline
@pytest.mark.parametrize("table", CREATED)
def test_every_created_table_enables_and_forces_row_security(table):
    """The list comes from the DDL itself: a new table without row security fails here."""
    (block,) = [b for b in _blocks(table) if "ENABLE ROW LEVEL SECURITY" in b]
    assert f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;" in block
    assert f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;" in block
    created = next(i for i, s in enumerate(pg_schema.STATEMENTS)
                   if s.startswith(f"CREATE TABLE IF NOT EXISTS {table} ("))
    assert created < next(i for i, s in enumerate(pg_schema.STATEMENTS) if f"'{table}'::regclass" in s)


@pytest.mark.offline
@pytest.mark.parametrize("table", CREATED)
def test_every_policy_checks_reads_and_writes_against_the_session_tenant(table):
    (block,) = [b for b in _blocks(table) if "tenant_isolation" in b]
    assert f"CREATE POLICY tenant_isolation ON {table} FOR ALL USING ({OWN_ROWS}) WITH CHECK ({OWN_ROWS});" in block


@pytest.mark.offline
def test_an_empty_session_tenant_is_treated_as_none():
    """After a transaction-local setting ends, a reused session reports `''`, not NULL: it must match no row."""
    assert pg_schema.OWN_ROWS == OWN_ROWS


@pytest.mark.offline
def test_the_rls_statements_alter_only_what_is_missing():
    """`ALTER TABLE` and `CREATE POLICY` lock the table exclusively: a normal start must run neither."""
    for statement in pg_schema.STATEMENTS:
        text = " ".join(statement.split())
        if "ROW LEVEL SECURITY" in text or "CREATE POLICY" in text:
            assert text.startswith("DO $$ BEGIN IF NOT "), text[:80]
            for change in ("ENABLE ROW LEVEL SECURITY", "CREATE POLICY"):
                if change in text:
                    guard = "relrowsecurity AND relforcerowsecurity" if change.startswith("ENABLE") else "pg_policy"
                    assert guard in text[:text.index(change)]


@pytest.mark.offline
def test_only_deadlines_has_the_count_policy_and_it_is_select_only():
    ddl = " ".join("\n".join(pg_schema.STATEMENTS).split())
    assert ddl.count("CREATE POLICY") == len(CREATED) + 1
    assert ("CREATE POLICY cross_tenant_count ON deadlines FOR SELECT "
            "USING (active AND current_setting('app.count_all_tenants', true) = 'on');") in ddl


# ----------------------------------------------------------------------------- the role guard
class RoleSession(Session):
    def __init__(self, role):
        super().__init__()
        self.role = role

    def execute(self, query, params=()):
        super().execute(query, params)
        role = self.role

        class Cursor:
            def fetchone(self):
                return role

        return Cursor()


@pytest.mark.offline
@pytest.mark.parametrize("role", [
    pytest.param({"rolsuper": True, "rolbypassrls": False}, id="superuser"),
    pytest.param({"rolsuper": False, "rolbypassrls": True}, id="bypassrls"),
    pytest.param({"rolsuper": True, "rolbypassrls": True}, id="both"),
    pytest.param(None, id="role not found"),
    pytest.param({"rolsuper": None, "rolbypassrls": None}, id="unreadable")])
def test_schema_setup_refuses_a_role_that_may_skip_row_security_before_any_ddl(role):
    session = RoleSession(role)
    with pytest.raises(StorageError, match="BYPASSRLS"):
        pg_schema.ensure_postgres_tables(_connect(session, []))
    ((query, _),) = session.statements
    assert "pg_roles" in query and "current_user" in query


@pytest.mark.offline
def test_a_restricted_role_gets_the_schema():
    session = RoleSession({"rolsuper": False, "rolbypassrls": False})
    pg_schema.ensure_postgres_tables(_connect(session, []))
    assert [q for q, _ in session.statements[2:]] == list(pg_schema.STATEMENTS)
