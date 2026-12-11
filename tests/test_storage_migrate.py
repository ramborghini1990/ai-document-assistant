"""`python -m app.storage.migrate` (ADR 0005), offline: a real SQLite source and an in-memory target double with
transaction semantics."""
import copy
import logging
import subprocess
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.database.database import create_document, create_user
from app.domain.alerts import AlertKey
from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.storage import migrate as cli
from app.storage import migration_plan as mp
from app.storage.errors import MigrationError, MigrationRolledBack, StorageError
from app.storage.factory import build_sqlite_repositories
from app.storage.protocols import ReviewEdit

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
URL = "postgresql://app:s3cr3t-pw@db.invalid:5432/app"


class FakeDatabase:
    """Committed tables plus a journal of what each transaction did."""

    def __init__(self):
        self.tables = {}
        self.has_schema = False
        self.events = []
        self.lose_inserts_into = None
        self.fail_with = None

    @contextmanager
    def connect(self):
        if self.fail_with is not None:
            raise self.fail_with
        working = copy.deepcopy(self.tables)
        try:
            yield (self, working)
        except BaseException:
            self.events.append("rollback")
            raise
        self.tables = working
        self.events.append("commit")

    def ensure_schema(self):
        self.has_schema = True
        self.events.append("schema")

    def snapshot(self):
        return copy.deepcopy(self.tables)


class FakeTarget:
    def __init__(self, session):
        self.database, self.tables = session
        self.read_only = False

    def set_read_only(self):
        self.read_only = True
        self.database.events.append("read_only")

    def lock(self):
        self.database.events.append("lock")

    def present_tables(self):
        return {t.name for t in mp.TABLES} if self.database.has_schema else set()

    def fetch(self, table, wanted):
        assert self.database.has_schema, "reading a table that does not exist"
        key = "tenant_id" if table in ("company_profile", "kpi_snapshots", "model_usage") else "id"     # keyed by tenant
        scope = {"alert_recipients": "tenant_id", "alert_log": "deadline_id", "alert_outbox": "deadline_id"}.get(table)
        return [dict(r) for r in self.tables.get(table, [])
                if r.get(key) in wanted.ids or r.get("document_id") in wanted.document_ids
                or (scope is not None and r.get(scope) in wanted.scope)]

    def insert(self, table, row):
        assert not self.read_only, "a dry run must not write"
        if table != self.database.lose_inserts_into:
            self.tables.setdefault(table, []).append(dict(row))


def seed(filename="segreto.pdf"):
    repos = build_sqlite_repositories(lambda: NOW)
    user = create_user()
    doc = repos.documents.add(user, filename, tenant_id="a").document_id
    repos.documents.save_pages(doc, [{"page_number": 1, "text": "testo riservato"}], tenant_id="a")
    value = FieldValue("valore-riservato", "valore-riservato", FieldStatus.EXTRACTED)
    record = Record(filename, 1, {"campo": value}, source_document_id=doc, record_key="p1-r1")
    repos.extractions.save_result(doc, ExtractionResult("schema_x", "module_x", (record,)), tenant_id="a")
    repos.reviews.record_edits(doc, [ReviewEdit("schema_x", "campo", FieldValue("z", "z", FieldStatus.EDITED), value)],
                               reviewer_id="auditor", tenant_id="a")
    repos.deadlines.upsert("dl-1", "module_x", "schema_x", "campo", "descrizione riservata", "2027-01-31", [7],
                           source_document=filename, source_document_id=doc, tenant_id="a")
    repos.jobs.create("k", user, {}, tenant_id="a")
    repos.profiles.save("Azienda riservata", tenant_id="a")
    conversation = repos.conversations.create(user, tenant_id="a").conversation_id
    repos.conversations.add_messages(conversation, [("user", "domanda riservata")], tenant_id="a")
    repos.recipients.add("email", "riservato@example.com", tenant_id="a")
    repos.alert_log.record("dl-1", "2027-01-31", 7, "email", "riservato@example.com", "sent", tenant_id="a")
    repos.outbox.enqueue([AlertKey("dl-1", "2027-01-31", 30, "email", "riservato@example.com")], tenant_id="a")
    repos.kpis.record("2026-11-30", active=1, overdue=0, due_soon=1, tenant_id="a")
    repos.usage.reserve("2026-11", "extraction", 4, limit=None, tenant_id="a")
    stranger = create_user()                       # one erased user: leaves a ledger row and no other row behind
    repos.conversations.create(stranger, tenant_id="a")
    repos.privacy.erase_user(stranger, alias_for=lambda ledger_id: "erased:" + ledger_id, requested_by="admin",
                             tenant_id="a")
    return repos, user, doc


def run(database, path, *, dry_run):
    return cli.run_migration(path, dry_run=dry_run, connect=database.connect, ensure_schema=database.ensure_schema,
                             target=FakeTarget)


def total(mapping):
    return sum(len(v) for v in mapping.values())


# ----------------------------------------------------------------------------- orchestration
@pytest.mark.offline
def test_a_dry_run_writes_nothing_and_creates_no_schema(isolated_database):
    seed()
    database = FakeDatabase()
    report = run(database, isolated_database, dry_run=True)
    assert database.tables == {} and not database.has_schema and database.events == ["read_only", "commit"]
    assert not report.blocked and not report.written


@pytest.mark.offline
def test_a_dry_run_on_an_empty_target_counts_every_row_as_new(isolated_database):
    seed()
    report = run(FakeDatabase(), isolated_database, dry_run=True)
    assert {t: len(r) for t, r in report.comparison.to_insert.items()} == {t.name: 1 for t in mp.TABLES}


@pytest.mark.offline
def test_applying_creates_the_schema_locks_and_inserts_everything(isolated_database):
    seed()
    database = FakeDatabase()
    report = run(database, isolated_database, dry_run=False)
    assert report.written and database.events == ["schema", "lock", "commit"]
    assert {t: len(r) for t, r in database.tables.items()} == {t.name: 1 for t in mp.TABLES}


@pytest.mark.offline
def test_a_second_run_inserts_nothing(isolated_database):
    seed()
    database = FakeDatabase()
    run(database, isolated_database, dry_run=False)
    before = database.snapshot()
    report = run(database, isolated_database, dry_run=False)
    assert not report.blocked and total(report.comparison.to_insert) == 0 and database.tables == before
    assert all(report.comparison.identical[t.name] == 1 for t in mp.TABLES)


@pytest.mark.offline
def test_a_later_run_inserts_only_the_new_rows(isolated_database):
    repos, user, _ = seed()
    database = FakeDatabase()
    run(database, isolated_database, dry_run=False)
    repos.documents.add(user, "nuovo.pdf", tenant_id="a")
    report = run(database, isolated_database, dry_run=False)
    assert total(report.comparison.to_insert) == 1 and len(database.tables["documents"]) == 2


@pytest.mark.offline
def test_one_conflict_writes_nothing(isolated_database):
    repos, user, _ = seed()
    database = FakeDatabase()
    run(database, isolated_database, dry_run=False)
    database.tables["deadlines"][0]["active"] = False
    repos.documents.add(user, "nuovo.pdf", tenant_id="a")
    before = database.snapshot()
    report = run(database, isolated_database, dry_run=False)
    assert report.blocked and not report.written and database.tables == before
    assert [(c.table, c.columns) for c in report.comparison.conflicts] == [("deadlines", ("active",))]


@pytest.mark.offline
@pytest.mark.parametrize("table", ["alert_recipients", "alert_log", "alert_outbox"])
def test_the_same_alert_row_under_another_id_in_the_target_blocks(isolated_database, table):
    seed()
    database = FakeDatabase()
    run(database, isolated_database, dry_run=False)
    database.tables[table][0]["id"] = "scritto-in-postgres"
    before = database.snapshot()
    report = run(database, isolated_database, dry_run=False)
    assert report.blocked and database.tables == before
    assert [(c.table, c.code) for c in report.comparison.conflicts] == [(table, "already_stored")]


@pytest.mark.offline
def test_one_invalid_source_row_never_reaches_the_target(isolated_database):
    seed()
    create_document(create_user(), "legacy.pdf")                    # no tenant yet
    database = FakeDatabase()
    report = run(database, isolated_database, dry_run=False)
    assert report.blocked and report.comparison is None and database.events == []
    assert [p.code for p in report.plan.problems] == ["missing_tenant"]


@pytest.mark.offline
def test_a_failed_verification_rolls_back(isolated_database):
    seed()
    database = FakeDatabase()
    database.lose_inserts_into = "review_events"
    with pytest.raises(MigrationRolledBack, match="review_events"):
        run(database, isolated_database, dry_run=False)
    assert database.tables == {} and database.events[-1] == "rollback"


@pytest.mark.offline
def test_users_without_activity_get_the_configured_default_tenant(isolated_database, monkeypatch):
    seed()
    idle = create_user()
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    database = FakeDatabase()
    report = run(database, isolated_database, dry_run=False)
    assert report.plan.users_without_activity == 1
    assert [u["tenant_id"] for u in database.tables["users"] if u["id"] == idle] == ["acme"]


@pytest.mark.offline
@pytest.mark.parametrize("dry_run", [True, False])
def test_a_dry_run_says_which_target_rows_it_could_not_compare(wired, caplog, dry_run):
    """Row-level security hides a tenant that only the target has (ADR 0010): a clean dry run must not read as proof."""
    seed()
    with caplog.at_level(logging.INFO, logger="app"):
        assert cli.main(["--dry-run"] if dry_run else []) == 0
    assert ("migration_dry_run_scope" in caplog.text) is dry_run


# ----------------------------------------------------------------------------- command line
@pytest.fixture
def wired(monkeypatch):
    """The command line, with the PostgreSQL pieces replaced by the double."""
    database = FakeDatabase()
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setattr(cli, "connection", database.connect)
    monkeypatch.setattr(cli, "ensure_postgres_tables", lambda connect: database.ensure_schema())
    monkeypatch.setattr(cli, "PostgresMigrationTarget", FakeTarget)
    return database


@pytest.mark.offline
def test_the_cli_requires_database_url(caplog):
    assert cli.main(["--dry-run"]) == 2
    assert "DATABASE_URL" in caplog.text


@pytest.mark.offline
def test_exit_codes_for_success_blocked_and_configuration_error(wired, monkeypatch, tmp_path):
    seed()
    assert cli.main(["--dry-run"]) == 0 and wired.tables == {}
    assert cli.main([]) == 0 and wired.tables["documents"]
    wired.tables["jobs"][0]["status"] = "failed"
    assert cli.main([]) == 1
    monkeypatch.setenv("DATABASE_URL", "sqlite:///x.db")
    assert cli.main([]) == 2
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "missing.db"))
    assert cli.main([]) == 2


@pytest.mark.offline
@pytest.mark.parametrize("failure, code", [
    (StorageError("cannot connect to PostgreSQL: refused"), 2),
    (MigrationRolledBack("a row appeared"), 1),
    (RuntimeError("Failing row contains (segreto.pdf, testo riservato) s3cr3t-pw"), 1)])
def test_failures_have_an_exit_code_and_never_echo_driver_details(wired, caplog, failure, code):
    seed()
    wired.fail_with = failure
    caplog.set_level(logging.INFO, logger="app")
    assert cli.main([]) == code
    assert "segreto" not in caplog.text and "s3cr3t-pw" not in caplog.text


@pytest.mark.offline
def test_the_output_has_no_url_password_page_text_filename_or_value(wired, caplog):
    seed()
    caplog.set_level(logging.INFO, logger="app")
    assert cli.main([]) == 0
    wired.tables["documents"][0]["filename"] = "altro-segreto.pdf"
    wired.tables["extraction_records"][0]["record_json"] = "{}"
    assert cli.main(["--dry-run"]) == 1
    for secret in ("s3cr3t-pw", "db.invalid", "segreto.pdf", "riservato", "riservata", "example.com"):
        assert secret not in caplog.text, secret
    assert "migration_conflict table=documents" in caplog.text and "columns=filename" in caplog.text


@pytest.mark.offline
def test_the_summary_reports_counts_tenants_and_users_without_activity(wired, caplog):
    seed()
    create_user()
    caplog.set_level(logging.INFO, logger="app")
    assert cli.main([]) == 0
    assert "migration_table table=documents source=1 inserted=1 identical=0" in caplog.text
    assert "migration_tenant tenant=a table=documents rows=1" in caplog.text
    assert "migration_users_without_activity count=1 assigned_tenant=default" in caplog.text
    assert "migration_active_jobs count=1" in caplog.text
    caplog.clear()
    assert cli.main(["--dry-run"]) == 0
    assert "migration_table table=documents source=1 to_insert=0 identical=1" in caplog.text


@pytest.mark.offline
def test_a_long_list_of_issues_is_capped_and_counted(wired, caplog):
    user = create_user()
    for index in range(cli.MAX_LISTED + 5):
        create_document(user, f"{index}.pdf")
    caplog.set_level(logging.INFO, logger="app")
    assert cli.main(["--dry-run"]) == 1
    assert caplog.text.count("migration_problem table=documents") == cli.MAX_LISTED
    assert f"total={cli.MAX_LISTED + 5}" in caplog.text


@pytest.mark.offline
def test_the_module_runs_with_python_dash_m():
    done = subprocess.run([sys.executable, "-W", "error::RuntimeWarning", "-m", "app.storage.migrate", "--help"],
                          cwd=ROOT, capture_output=True, text=True)
    assert done.returncode == 0 and "--dry-run" in done.stdout


@pytest.mark.offline
def test_a_rolled_back_migration_is_a_storage_error():
    assert issubclass(MigrationRolledBack, MigrationError) and issubclass(MigrationError, StorageError)
