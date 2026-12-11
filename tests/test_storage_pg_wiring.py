"""PostgreSQL backend, offline: connection handling, validation-before-transaction, statement shape and layering.
Real server behaviour (triggers, constraints, concurrency) is proved by the contract suite with
`TEST_DATABASE_URL`."""
import ast
import inspect
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.domain.alerts import AlertKey, DeliveryState
from app.domain.jobs import JobStatus
from app.domain.models import ExtractionResult, FieldStatus, FieldValue
from app.storage import pg_connection, protocols
from app.storage.errors import DeadlineIdConflict, DocumentIdConflict, NotFound, StorageError
from app.storage.factory import build_postgres_repositories, build_repositories, build_sqlite_repositories
from app.storage.protocols import ResultWrite, ReviewEdit

ROOT = Path(__file__).resolve().parent.parent
PG_FILES = sorted((ROOT / "app" / "storage").glob("pg_*.py"))
URL = "postgresql://app:s3cr%40t@db.invalid:5432/app"


# ----------------------------------------------------------------------------- scoped connection
class FakeDriverConnection:
    def __init__(self):
        self.log = []
        self.isolation_level = None

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        self.log.append("rollback")

    def close(self):
        self.log.append("close")


@pytest.fixture
def driver(monkeypatch):
    import psycopg
    made = []

    def connect(url, **options):
        made.append((url, options, FakeDriverConnection()))
        return made[-1][2]

    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setattr(psycopg, "connect", connect)
    return made


@pytest.mark.offline
def test_a_scoped_connection_commits_and_closes(driver):
    with pg_connection.connection():
        pass
    url, options, conn = driver[0]
    assert url == URL and options["connect_timeout"] > 0 and conn.log == ["commit", "close"]
    assert conn.isolation_level is not None                      # READ COMMITTED is set, not left to the server


@pytest.mark.offline
def test_a_scoped_connection_rolls_back_and_closes_on_error(driver):
    with pytest.raises(KeyError):
        with pg_connection.connection():
            raise KeyError("boom")
    assert driver[0][2].log == ["rollback", "close"]


@pytest.mark.offline
def test_connecting_without_database_url_is_an_error():
    with pytest.raises(StorageError, match="DATABASE_URL"):
        with pg_connection.connection():
            pass


@pytest.mark.offline
def test_a_connection_failure_never_exposes_the_password(monkeypatch):
    import psycopg

    def refuse(url, **options):
        raise psycopg.OperationalError(f"failed for {url} (password s3cr@t / s3cr%40t)")

    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setattr(psycopg, "connect", refuse)
    with pytest.raises(StorageError) as caught:
        with pg_connection.connection():
            pass
    text = str(caught.value)
    assert "cannot connect" in text and "s3cr" not in text and caught.value.__suppress_context__


# ----------------------------------------------------------------------------- repositories on a recording session
class Cursor:
    def __init__(self, one=None, count=0):
        self._one, self.rowcount = one, count

    def fetchone(self):
        return self._one

    def fetchall(self):
        return []


#: The statement that binds a transaction to its tenant (ADR 0010). The doubles record it apart from the SQL under test.
BIND = "SELECT set_config(%s, %s, true)"


class Session:
    def __init__(self, *cursors):
        self.statements = []
        self.settings = []
        self._cursors = list(cursors)

    def execute(self, query, params=()):
        if query == BIND:
            self.settings.append(tuple(params))
            return Cursor()
        self.statements.append((query, tuple(params)))
        return self._cursors.pop(0) if self._cursors else Cursor()

    def executemany(self, query, rows):
        self.statements.append((query, tuple(rows)))


def _repos(session):
    @contextmanager
    def connect():
        yield session

    return build_postgres_repositories(connect=connect)


def _never():
    raise AssertionError("a connection was opened for invalid input")


INVALID = [
    lambda r: r.documents.add("", "x.pdf"), lambda r: r.documents.add("u", " "),
    lambda r: r.documents.get(""), lambda r: r.documents.mark_removed(""),
    lambda r: r.documents.save_pages("d", []), lambda r: r.documents.save_pages("d", [{"page_number": 1}]),
    lambda r: r.documents.save_pages("d", [{"page_number": 1, "text": "\ud800"}]),
    lambda r: r.extractions.save_result("d", None), lambda r: r.extractions.load_result("d", ""),
    lambda r: r.reviews.record_edits("d", [], reviewer_id="rev"),
    lambda r: r.extractions.replace_results([]),
    lambda r: r.reviews.record_edits("d", [object()], reviewer_id=""),
    lambda r: r.deadlines.upsert("i", "m", "s", "f", "d", "2027-13-01", [1]),
    lambda r: r.deadlines.deactivate_missing([], "d1"),
    lambda r: r.jobs.create("", "rev", {}), lambda r: r.jobs.create("k", "rev", []),
    lambda r: r.jobs.list_jobs(limit=0), lambda r: r.jobs.update_progress("j", 5, 3),
    lambda r: r.jobs.mark_succeeded("j", {"k": float("nan")}), lambda r: r.jobs.mark_failed("j", "", "m"),
    lambda r: r.jobs.fail_if_stale("j", status=JobStatus.FAILED, older_than_seconds=1, error_code="c",
                                   error_message="m"),
    lambda r: r.users.ensure(" "), lambda r: r.jobs.get("j", tenant_id=" "),
    lambda r: r.recipients.add("fax", "a@b.it"), lambda r: r.recipients.deactivate(""),
    lambda r: r.alert_log.record("d", "2027-01-31", "7", "email", "a@b.it", "sent"),
    lambda r: r.alert_log.was_sent("", "2027-01-31", 7, "email", "a@b.it"),
    lambda r: r.privacy.user_footprint(" "), lambda r: r.privacy.recipient_footprint("fax", "a@b.it"),
    lambda r: r.privacy.erase_user("", alias_for=lambda i: "x", requested_by="a"),
    lambda r: r.privacy.erase_user("u", alias_for=lambda i: "x", requested_by=" "),
    lambda r: r.privacy.erase_recipient("fax", "a@b.it", alias_for=lambda i: "x", requested_by="a"),
]


@pytest.mark.offline
@pytest.mark.parametrize("call", INVALID)
def test_invalid_input_opens_no_connection(call):
    with pytest.raises(ValueError):
        call(build_postgres_repositories(connect=_never))


@pytest.mark.offline
@pytest.mark.parametrize("name,call", [
    ("claim", lambda j: j.claim_running("j", tenant_id="t")),
    ("progress", lambda j: j.update_progress("j", 1, 2, tenant_id="t")),
    ("succeed", lambda j: j.mark_succeeded("j", {}, tenant_id="t")),
    ("fail", lambda j: j.mark_failed("j", "c", "m", tenant_id="t")),
    ("stale", lambda j: j.fail_if_stale("j", status=JobStatus.RUNNING, older_than_seconds=1, error_code="c",
                                        error_message="m", tenant_id="t"))])
@pytest.mark.parametrize("count", [0, 1])
def test_each_job_transition_is_one_conditional_update(name, call, count):
    session = Session(Cursor(count=count))
    assert call(_repos(session).jobs) is (count == 1)
    ((sql, params),) = session.statements
    assert sql.startswith("UPDATE jobs SET") and re.search(r"WHERE id = %s AND tenant_id = %s AND status", sql)
    assert "t" in params and sql.count("%s") == len(params)


@pytest.mark.offline
def test_a_taken_document_id_is_a_conflict():
    session = Session(Cursor(one={"found": 1}), Cursor(one=None))
    with pytest.raises(DocumentIdConflict):
        _repos(session).documents.add("u", "x.pdf", document_id="d1", tenant_id="t")
    assert "ON CONFLICT (id) DO NOTHING" in session.statements[-1][0]


@pytest.mark.offline
def test_an_unknown_user_is_not_found_before_any_insert():
    session = Session(Cursor(one=None))
    with pytest.raises(NotFound):
        _repos(session).documents.add("u", "x.pdf", tenant_id="t")
    assert len(session.statements) == 1 and session.statements[0][1] == ("t", "u")


@pytest.mark.offline
def test_a_skipped_deadline_upsert_is_a_conflict_in_one_statement():
    session = Session(Cursor(one=None))
    with pytest.raises(DeadlineIdConflict):
        _repos(session).deadlines.upsert("i", "m", "s", "f", "d", "2027-01-31", [1], tenant_id="t")
    ((sql, _),) = session.statements
    assert "WHERE deadlines.tenant_id = EXCLUDED.tenant_id" in sql and "RETURNING id" in sql


@pytest.mark.offline
def test_a_skipped_sent_entry_is_refused_in_one_statement():
    from app.storage.errors import AlertAlreadySent

    session = Session(Cursor(one=None))
    with pytest.raises(AlertAlreadySent):
        _repos(session).alert_log.record("d", "2027-01-31", 7, "email", "a@b.it", "sent", tenant_id="t")
    ((sql, _),) = session.statements
    assert "ON CONFLICT (tenant_id, deadline_id, due_date, threshold_days, channel, recipient)" in sql
    assert "WHERE status = 'sent' DO NOTHING RETURNING id" in sql


@pytest.mark.offline
def test_an_empty_deactivation_scope_issues_no_statement():
    assert build_postgres_repositories(connect=_never).deadlines.deactivate_missing(["k"], []) == 0


# ----------------------------------------------------------------------------- the tenant of the transaction (ADR 0010)
class _Reached(Exception):
    """Raised by the recorder at the first statement after the binding: nothing needs a result."""


class FirstStatements:
    def __init__(self):
        self.statements = []

    def execute(self, query, params=()):
        self.statements.append((query, tuple(params)))
        if len(self.statements) == 2:
            raise _Reached
        return Cursor()

    def executemany(self, query, rows):
        self.execute(query, rows)


def _edit():
    old = FieldValue("1", "1", FieldStatus.EXTRACTED)
    return ReviewEdit(schema_name="s", field_name="f", old_value=old,
                      new_value=FieldValue("2", "2", FieldStatus.EDITED))


SENT = ("dl", "2027-01-31", 30, "email", "a@b.it")
BOUND_CALLS = {
    "users.create": lambda r: r.users.create(tenant_id="t"),
    "users.ensure": lambda r: r.users.ensure("u", tenant_id="t"),
    "documents.add": lambda r: r.documents.add("u", "x.pdf", tenant_id="t"),
    "documents.get": lambda r: r.documents.get("d", tenant_id="t"),
    "documents.list_documents": lambda r: r.documents.list_documents(tenant_id="t"),
    "documents.mark_removed": lambda r: r.documents.mark_removed("d", tenant_id="t"),
    "documents.save_pages": lambda r: r.documents.save_pages("d", [{"page_number": 1, "text": "x"}], tenant_id="t"),
    "documents.get_pages": lambda r: r.documents.get_pages("d", tenant_id="t"),
    "extractions.save_result": lambda r: r.extractions.save_result("d", ExtractionResult("s", "m"), tenant_id="t"),
    "extractions.load_result": lambda r: r.extractions.load_result("d", "s", tenant_id="t"),
    "extractions.list_schemas": lambda r: r.extractions.list_schemas("d", tenant_id="t"),
    "extractions.delete_for_document": lambda r: r.extractions.delete_for_document("d", tenant_id="t"),
    "extractions.replace_results": lambda r: r.extractions.replace_results(
        [ResultWrite("d", ExtractionResult("s", "m"), None)], tenant_id="t"),
    "reviews.record_edits": lambda r: r.reviews.record_edits("d", [_edit()], reviewer_id="rev", tenant_id="t"),
    "reviews.list_events": lambda r: r.reviews.list_events("d", tenant_id="t"),
    "deadlines.upsert": lambda r: r.deadlines.upsert("i", "m", "s", "f", "d", "2027-01-31", [1], tenant_id="t"),
    "deadlines.sync_documents": lambda r: r.deadlines.sync_documents([], expected={"d": {}}, tenant_id="t"),
    "deadlines.list_active": lambda r: r.deadlines.list_active(tenant_id="t"),
    "deadlines.deactivate_for_document": lambda r: r.deadlines.deactivate_for_document("d", tenant_id="t"),
    "deadlines.deactivate_missing": lambda r: r.deadlines.deactivate_missing([], ["d"], tenant_id="t"),
    "deadlines.deactivate_all": lambda r: r.deadlines.deactivate_all(tenant_id="t"),
    "deadlines.count_active_other_tenants": lambda r: r.deadlines.count_active_other_tenants(tenant_id="t"),
    "jobs.create": lambda r: r.jobs.create("k", "rev", {}, tenant_id="t"),
    "jobs.get": lambda r: r.jobs.get("j", tenant_id="t"),
    "jobs.list_jobs": lambda r: r.jobs.list_jobs(tenant_id="t"),
    "jobs.claim_running": lambda r: r.jobs.claim_running("j", tenant_id="t"),
    "jobs.update_progress": lambda r: r.jobs.update_progress("j", 1, 2, tenant_id="t"),
    "jobs.mark_succeeded": lambda r: r.jobs.mark_succeeded("j", {}, tenant_id="t"),
    "jobs.mark_failed": lambda r: r.jobs.mark_failed("j", "c", "m", tenant_id="t"),
    "jobs.fail_if_stale": lambda r: r.jobs.fail_if_stale("j", status=JobStatus.RUNNING, older_than_seconds=1,
                                                         error_code="c", error_message="m", tenant_id="t"),
    "profiles.get": lambda r: r.profiles.get(tenant_id="t"),
    "profiles.save": lambda r: r.profiles.save("Azienda", tenant_id="t"),
    "conversations.create": lambda r: r.conversations.create("u", tenant_id="t"),
    "conversations.get": lambda r: r.conversations.get("c", tenant_id="t"),
    "conversations.add_messages": lambda r: r.conversations.add_messages("c", [("user", "x")], tenant_id="t"),
    "conversations.list_messages": lambda r: r.conversations.list_messages("c", tenant_id="t"),
    "recipients.add": lambda r: r.recipients.add("email", "a@b.it", tenant_id="t"),
    "recipients.list_active": lambda r: r.recipients.list_active(tenant_id="t"),
    "recipients.deactivate": lambda r: r.recipients.deactivate("x", tenant_id="t"),
    "recipients.deactivate_all": lambda r: r.recipients.deactivate_all(tenant_id="t"),
    "alert_log.was_sent": lambda r: r.alert_log.was_sent(*SENT, tenant_id="t"),
    "alert_log.record": lambda r: r.alert_log.record(*SENT, "failed", tenant_id="t"),
    "outbox.enqueue": lambda r: r.outbox.enqueue([AlertKey(*SENT)], tenant_id="t"),
    "outbox.unavailable": lambda r: r.outbox.unavailable([AlertKey(*SENT)], tenant_id="t"),
    "outbox.claim": lambda r: r.outbox.claim([AlertKey(*SENT)], stale_after_seconds=1, tenant_id="t"),
    "outbox.finish": lambda r: r.outbox.finish("token", DeliveryState.SENT, tenant_id="t"),
    "kpis.record": lambda r: r.kpis.record("2026-11-30", active=1, overdue=0, due_soon=0, tenant_id="t"),
    "kpis.get": lambda r: r.kpis.get("2026-11", tenant_id="t"),
    "usage.reserve": lambda r: r.usage.reserve("2026-12", "extraction", 1, limit=5, tenant_id="t"),
    "usage.release": lambda r: r.usage.release("2026-12", "extraction", 1, tenant_id="t"),
    "usage.used": lambda r: r.usage.used("2026-12", "extraction", tenant_id="t"),
    "privacy.user_footprint": lambda r: r.privacy.user_footprint("u", tenant_id="t"),
    "privacy.recipient_footprint": lambda r: r.privacy.recipient_footprint("email", "a@b.it", tenant_id="t"),
    "privacy.erase_user": lambda r: r.privacy.erase_user("u", alias_for=lambda i: "erased:x", requested_by="admin",
                                                         tenant_id="t"),
    "privacy.erase_recipient": lambda r: r.privacy.erase_recipient(
        "email", "a@b.it", alias_for=lambda i: "erased:x", requested_by="admin", tenant_id="t"),
    "privacy.list_ledger": lambda r: r.privacy.list_ledger(tenant_id="t"),
    "privacy.erased_users": lambda r: r.privacy.erased_users(tenant_id="t"),
}


@pytest.mark.offline
def test_the_binding_table_covers_every_protocol_method():
    declared = {f"{attribute}.{name}" for protocol, attribute in PAIRS.items()
                for name in _methods(getattr(protocols, protocol))}
    assert declared == set(BOUND_CALLS)


@pytest.mark.offline
@pytest.mark.parametrize("method", sorted(BOUND_CALLS))
def test_every_repository_method_binds_its_tenant_first(method):
    session = FirstStatements()
    with pytest.raises(_Reached):
        BOUND_CALLS[method](_repos(session))
    assert session.statements[0] == (BIND, ("app.tenant_id", "t"))


# ----------------------------------------------------------------------------- contract shape and selection
PAIRS = {"DocumentRepository": "documents", "ExtractionRepository": "extractions", "ReviewRepository": "reviews",
         "DeadlineRepository": "deadlines", "JobRepository": "jobs", "UserDirectory": "users",
         "ProfileRepository": "profiles", "ConversationRepository": "conversations",
         "RecipientRepository": "recipients", "AlertLogRepository": "alert_log",
         "AlertOutboxRepository": "outbox", "KpiSnapshotRepository": "kpis", "PrivacyRepository": "privacy",
         "ModelUsageRepository": "usage"}


def _methods(cls):
    return {n: f for n, f in inspect.getmembers(cls, inspect.isfunction) if not n.startswith("_")}


@pytest.mark.offline
@pytest.mark.parametrize("protocol,attribute", sorted(PAIRS.items()))
def test_the_pg_classes_expose_exactly_the_protocol_methods(protocol, attribute):
    implementation = type(getattr(build_postgres_repositories(connect=_never), attribute))
    declared = _methods(getattr(protocols, protocol))
    assert implementation.__name__.startswith("Postgres") and set(_methods(implementation)) == set(declared)
    for name, func in declared.items():
        assert inspect.signature(_methods(implementation)[name]).parameters.keys() == \
            inspect.signature(func).parameters.keys()


@pytest.mark.offline
def test_the_backend_follows_database_url_and_building_never_connects(monkeypatch):
    assert type(build_repositories().jobs) is type(build_sqlite_repositories().jobs)
    monkeypatch.setenv("DATABASE_URL", URL)                      # an unreachable host: nothing may connect yet
    assert type(build_repositories().jobs).__name__ == "PostgresJobRepository"
    monkeypatch.setenv("DATABASE_URL", "sqlite:///x.db")
    with pytest.raises(ValueError, match="DATABASE_URL"):
        build_repositories()


# ----------------------------------------------------------------------------- layering and SQL hygiene
@pytest.mark.offline
def test_importing_the_storage_package_loads_no_database_driver():
    code = ("import sys, app.storage, app.storage.factory; "
            "assert 'psycopg' not in sys.modules and 'psycopg_pool' not in sys.modules")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, capture_output=True)


@pytest.mark.offline
def test_psycopg_is_only_imported_lazily():
    for path in PG_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:                                   # module level only
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert not any(n.split(".")[0] in ("psycopg", "psycopg_pool") for n in names), \
                f"{path.name} imports the driver eagerly"


@pytest.mark.offline
def test_pg_statements_use_percent_s_and_never_interpolate_values():
    verbs = re.compile(r"\b(SELECT|INSERT INTO|UPDATE|DELETE FROM)\b")
    assert len(PG_FILES) >= 8
    for path in PG_FILES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.JoinedStr):
                literal = "".join(p.value for p in node.values if isinstance(p, ast.Constant))
                if verbs.search(literal):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            expr = ast.unparse(part.value)
                            assert re.fullmatch(r"rows\.[A-Z_]+_COLUMNS|seen", expr), f"{path.name}: {{{expr}}}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and verbs.search(node.value):
                assert "?" not in node.value, f"{path.name}: SQLite placeholder in {node.value!r}"


@pytest.mark.offline
def test_a_failing_rollback_does_not_hide_the_original_error(driver):
    def broken():
        raise OSError("connection already lost")

    with pytest.raises(KeyError):
        with pg_connection.raw_connection() as conn:
            conn.rollback = broken
            raise KeyError("boom")
    assert driver[0][2].log == ["close"]
