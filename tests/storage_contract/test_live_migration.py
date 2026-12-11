"""SQLite -> PostgreSQL migration against a real server (ADR 0005). Opt-in: only collected with `TEST_DATABASE_URL`;
every test gets its own throw-away schema. The source is the isolated SQLite file of the test."""
import dataclasses
import os
from datetime import date, datetime, timezone

import pytest

from app.alerts.store import upsert_deadline
from app.database.database import create_document, create_user
from app.domain.alerts import AlertKey, DeliveryState
from app.domain.jobs import JobStatus
from app.domain.models import ExtractionResult, FieldStatus, FieldValue, Record
from app.services import alerts
from app.services.bootstrap import build_default_context
from app.storage import migrate as cli
from app.storage import migration_plan as mp
from app.storage import pg_connection
from app.storage.errors import MigrationRolledBack
from app.storage.factory import build_postgres_repositories, build_sqlite_repositories
from app.storage.pg_migrate import PostgresMigrationTarget
from app.storage.pg_schema import ensure_postgres_tables
from app.storage.protocols import ReviewEdit
from app.storage.schema import ensure_storage_tables
from contract_support import admin_connection, refusal_reason, throwaway_schema

pytestmark = pytest.mark.postgres

TEST_URL = os.getenv("TEST_DATABASE_URL")
LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test
NOW = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
TENANTS = ("a", "b", "default")


@pytest.fixture
def target(monkeypatch):
    reason = refusal_reason(TEST_URL, LIVE_URL)
    if reason:
        pytest.fail(reason)
    with throwaway_schema(TEST_URL) as throwaway:
        monkeypatch.setenv("DATABASE_URL", throwaway.app_url)
        yield throwaway


def sql(target, statement, params=()):
    """Raw inspection as the administrator: every tenant's rows."""
    with admin_connection(target.admin_url) as db:
        return db.execute(statement, params or None).fetchall()


def count(target, table):
    return sql(target, f"SELECT COUNT(*) AS total FROM {table}")[0]["total"]


def tables_present():
    with pg_connection.connection() as db:
        return PostgresMigrationTarget(db).present_tables()


def migrate(path, *, dry_run=False):
    return cli.run_migration(path, dry_run=dry_run)


def seed():
    """Two tenants plus rows of the legacy writers, with every awkward value the repositories can produce."""
    repos = build_sqlite_repositories(lambda: NOW)           # one fixed time: only insertion order breaks ties
    owners = {}
    for tenant in ("a", "b"):
        user = create_user()
        owners[tenant] = user
        for name in ("z.pdf", "m.pdf", "a.pdf", "rimosso.pdf"):
            doc = repos.documents.add(user, name, tenant_id=tenant).document_id
            repos.documents.save_pages(doc, [{"page_number": 2, "text": "città\x00fine", "ocr": True},
                                             {"page_number": 1, "text": ""}], tenant_id=tenant)
            fields = {s.value.lower(): FieldValue("1,5", 1.5, s) for s in FieldStatus}
            records = tuple(Record(name, 1, fields, ("nota",), key, doc) for key in ("p1-r2", "p1-r1"))
            repos.extractions.save_result(
                doc, ExtractionResult("schema_x", "module_x", records, {name: "errore"}, (name,)), tenant_id=tenant)
            repos.extractions.save_result(doc, ExtractionResult("schema_y", None), tenant_id=tenant)
            old = FieldValue("1", 1, FieldStatus.EXTRACTED)
            repos.reviews.record_edits(
                doc, [ReviewEdit("schema_x", f, FieldValue("2", 2, FieldStatus.EDITED), old) for f in ("zz", "aa")],
                reviewer_id="auditor", tenant_id=tenant)
            repos.deadlines.upsert(f"dl-{tenant}-{name}", "module_x", "schema_x", "campo", "descrizione",
                                   "2027-01-31", [30, 7], source_document=name, source_page=1,
                                   source_document_id=doc, tenant_id=tenant)
            if name == "rimosso.pdf":
                repos.documents.mark_removed(doc, tenant_id=tenant)
                repos.deadlines.deactivate_for_document(doc, tenant_id=tenant)
        queued, running, done, failed = [repos.jobs.create("k", user, {"n": i}, tenant_id=tenant) for i in range(4)]
        for job in (running, done):
            repos.jobs.claim_running(job.job_id, tenant_id=tenant)
        repos.jobs.update_progress(running.job_id, 1, 3, tenant_id=tenant)
        repos.jobs.mark_succeeded(done.job_id, {"ok": True}, tenant_id=tenant)
        repos.jobs.mark_failed(failed.job_id, "code", "messaggio", tenant_id=tenant)
    stranger = create_user()                                 # one erased user: a ledger row, no other row left behind
    repos.conversations.create(stranger, tenant_id="a")
    repos.privacy.erase_user(stranger, alias_for=lambda ledger_id: f"erased:{ledger_id}", requested_by="admin",
                             tenant_id="a")
    legacy_user = create_user()                              # legacy writers: other timestamp format, no tenant column
    create_document(legacy_user, "vecchio.pdf")
    upsert_deadline("dl-legacy", "module_x", "schema_x", "campo", "descrizione", "2027-01-31", [7],
                    source_document="vecchio.pdf")
    ensure_storage_tables()                                  # stamps them with the default tenant
    idle_user = create_user()
    return repos, owners, idle_user


def everything(repos):
    """What the repositories answer, tenant by tenant, in their own order."""
    out = {}
    for tenant in TENANTS:
        documents = repos.documents.list_documents(tenant_id=tenant, include_removed=True)
        details = []
        for doc in documents:
            ident = doc.document_id
            schemas = repos.extractions.list_schemas(ident, tenant_id=tenant)
            details.append((repos.documents.get_pages(ident, tenant_id=tenant), schemas,
                            [repos.extractions.load_result(ident, s, tenant_id=tenant) for s in schemas],
                            repos.reviews.list_events(ident, tenant_id=tenant)))
        out[tenant] = (documents, details, repos.deadlines.list_active(tenant_id=tenant),
                       repos.jobs.list_jobs(limit=1000, tenant_id=tenant))
    return out


def test_the_repositories_read_the_same_objects_from_both_backends(isolated_database, target):
    repos, _, _ = seed()
    expected = everything(repos)
    assert migrate(isolated_database).written
    assert everything(build_postgres_repositories()) == expected
    assert {t: len(expected[t][0]) for t in TENANTS} == {"a": 4, "b": 4, "default": 1}


def seed_once_global(repos, owners):
    """Profile, chat, recipients and alert log of two tenants, with the awkward values of each."""
    conversations = {}
    for tenant in ("a", "b"):
        repos.profiles.save(f"Società {tenant}", "IT1", "via Roma", "", "", tenant_id=tenant)
        conversation = repos.conversations.create(owners[tenant], tenant_id=tenant).conversation_id
        repos.conversations.add_messages(conversation, [("user", "z"), ("assistant", "città\x00fine"), ("user", "")],
                                         tenant_id=tenant)
        conversations[tenant] = conversation
        repos.recipients.add("sms", "+393331234567", tenant_id=tenant)
        repos.recipients.add("email", "qualita@example.com", tenant_id=tenant)
        gone = repos.recipients.add("email", "spento@example.com", tenant_id=tenant)
        repos.recipients.deactivate(gone.recipient_id, tenant_id=tenant)
        for status, threshold in (("failed", 7), ("sent", 7), ("sent", -1)):
            repos.alert_log.record(f"dl-{tenant}-z.pdf", "2027-01-31", threshold, "email", "qualita@example.com", status,
                                   tenant_id=tenant)
        repos.outbox.enqueue([delivery(tenant, 15)], tenant_id=tenant)                     # waiting
        repos.outbox.claim([delivery(tenant, 30)], stale_after_seconds=900, tenant_id=tenant)   # never reported back
        repos.kpis.record("2026-11-30", active=3, overdue=1, due_soon=2, tenant_id=tenant)
    return conversations


def delivery(tenant, threshold):
    return AlertKey(f"dl-{tenant}-z.pdf", "2027-01-31", threshold, "email", "qualita@example.com")


def once_global(repos, conversations):
    return {tenant: (repos.profiles.get(tenant_id=tenant), repos.conversations.get(ident, tenant_id=tenant),
                     repos.conversations.list_messages(ident, tenant_id=tenant),
                     repos.recipients.list_active(tenant_id=tenant),
                     [repos.alert_log.was_sent(f"dl-{tenant}-z.pdf", "2027-01-31", t, "email", "qualita@example.com",
                                               tenant_id=tenant) for t in (7, -1, 30)],
                     repos.outbox.unavailable([delivery(tenant, t) for t in (30, 15)], tenant_id=tenant),
                     repos.kpis.get("2026-11", tenant_id=tenant))
            for tenant, ident in conversations.items()}


def test_the_once_global_tables_are_read_the_same_from_both_backends(isolated_database, target):
    repos, owners, _ = seed()
    conversations = seed_once_global(repos, owners)
    expected = once_global(repos, conversations)
    assert migrate(isolated_database).written
    assert once_global(build_postgres_repositories(), conversations) == expected
    assert expected["a"][4] == [True, True, False] and len(expected["a"][2]) == 3
    assert expected["a"][5] == {delivery("a", 30): DeliveryState.SENDING} and count(target, "alert_outbox") == 4
    second = migrate(isolated_database)
    assert second.written and not any(second.comparison.to_insert.values())


def test_a_recipient_added_in_postgres_first_blocks_the_migration(isolated_database, target):
    repos, owners, _ = seed()
    seed_once_global(repos, owners)
    ensure_postgres_tables()
    build_postgres_repositories().recipients.add("email", "qualita@example.com", tenant_id="a")
    report = migrate(isolated_database)
    assert report.blocked and [(c.table, c.code) for c in report.comparison.conflicts] == [
        ("alert_recipients", "already_stored")]
    assert count(target, "documents") == 0


def test_listing_order_is_preserved_when_timestamps_tie(isolated_database, target):
    seed()
    migrate(isolated_database)
    repos = build_postgres_repositories(lambda: NOW)         # the same time again: only `seq` can put it last
    documents = repos.documents.list_documents(tenant_id="a", include_removed=True)
    assert [d.filename for d in documents] == ["z.pdf", "m.pdf", "a.pdf", "rimosso.pdf"]
    events = repos.reviews.list_events(documents[0].document_id, tenant_id="a")
    assert [e.field_name for e in events] == ["zz", "aa"]
    later = repos.documents.add(documents[0].user_id, "dopo.pdf", tenant_id="a")     # the identity keeps working
    assert repos.documents.list_documents(tenant_id="a")[-1].document_id == later.document_id


def test_users_keep_their_ids_and_creation_times(isolated_database, target):
    _, owners, idle = seed()
    migrate(isolated_database)
    stored = {(r["tenant_id"], r["id"]) for r in sql(target, "SELECT tenant_id, id FROM users")}
    assert {("a", owners["a"]), ("b", owners["b"]), ("default", idle)} <= stored and len(stored) == 4
    source = {r["id"]: r["created_at"] for r in cli.read_source(isolated_database)["users"]}
    assert all(r["created_at"] == source[r["id"]] for r in sql(target, "SELECT id, created_at FROM users"))


def test_a_rerun_is_a_no_op(isolated_database, target):
    seed()
    first = migrate(isolated_database)
    before = [sql(target, f"SELECT * FROM {t.name} ORDER BY 1, 2, 3") for t in mp.TABLES]
    second = migrate(isolated_database)
    assert second.written and not any(second.comparison.to_insert.values())
    assert second.comparison.identical == {t.name: len(first.plan.rows[t.name]) for t in mp.TABLES}
    assert [sql(target, f"SELECT * FROM {t.name} ORDER BY 1, 2, 3") for t in mp.TABLES] == before


def test_review_events_are_copied_and_stay_append_only(isolated_database, target):
    import psycopg

    seed()
    migrate(isolated_database)
    assert count(target, "review_events") == 16
    for attack in ("UPDATE review_events SET reviewer_id = 'x'", "DELETE FROM review_events"):
        with pytest.raises(psycopg.DatabaseError, match="append-only"):
            with admin_connection(target.admin_url) as conn:
                conn.execute(attack)


def test_a_conflict_leaves_the_target_untouched(isolated_database, target):
    repos, owners, _ = seed()
    migrate(isolated_database)
    sql_target = build_postgres_repositories()
    sql_target.deadlines.deactivate_all(tenant_id="a")
    repos.documents.add(owners["a"], "nuovo.pdf", tenant_id="a")
    report = migrate(isolated_database)
    assert report.blocked and {c.table for c in report.comparison.conflicts} == {"deadlines"}
    assert count(target, "documents") == 9                                    # the new source document was not copied


def test_a_failure_half_way_leaves_no_row(isolated_database, target):
    seed()

    class Failing(PostgresMigrationTarget):
        def insert(self, table, row):
            if table == "jobs":
                raise MigrationRolledBack("stopped on purpose")
            super().insert(table, row)

    with pytest.raises(MigrationRolledBack):
        cli.run_migration(isolated_database, dry_run=False, target=Failing)
    assert tables_present() == {t.name for t in mp.TABLES}
    assert [count(target, t.name) for t in mp.TABLES] == [0] * len(mp.TABLES)


def test_a_dry_run_leaves_an_empty_schema_empty(isolated_database, target):
    seed()
    report = migrate(isolated_database, dry_run=True)
    assert not report.blocked and len(report.comparison.to_insert["documents"]) == 9
    assert tables_present() == set()


def test_a_dry_run_after_the_migration_finds_nothing_to_insert(isolated_database, target):
    seed()
    migrate(isolated_database)
    report = migrate(isolated_database, dry_run=True)
    assert not report.blocked and not any(report.comparison.to_insert.values())


def test_two_tenants_stay_isolated(isolated_database, target):
    seed()
    migrate(isolated_database)
    repos = build_postgres_repositories()
    (first, *_) = repos.documents.list_documents(tenant_id="a")
    assert repos.documents.get(first.document_id, tenant_id="b") is None
    assert repos.documents.get_pages(first.document_id, tenant_id="b") == ()
    assert {d.tenant_id for d in repos.deadlines.list_active(tenant_id="b")} == {"b"}


def _take_the_legacy_deadline(tenant):
    ensure_postgres_tables()
    build_postgres_repositories().deadlines.upsert("dl-legacy", "m", "s", "f", "altro", "2027-01-31", [1],
                                                   tenant_id=tenant)


def test_an_id_already_taken_by_another_tenant_is_a_conflict(isolated_database, target):
    seed()
    _take_the_legacy_deadline("b")                               # a tenant of the source, but not the row's
    report = migrate(isolated_database)
    assert [(c.table, c.key, c.code) for c in report.comparison.conflicts] == [
        ("deadlines", "dl-legacy", "other_tenant")]
    assert count(target, "documents") == 0


def test_an_id_taken_by_a_tenant_outside_the_source_stops_the_insert(isolated_database, target):
    """Row-level security hides that tenant from the comparison (ADR 0010): the primary key still refuses the row."""
    seed()
    _take_the_legacy_deadline("intruso")
    assert not migrate(isolated_database, dry_run=True).blocked
    with pytest.raises(MigrationRolledBack, match="deadlines"):
        migrate(isolated_database)
    assert count(target, "documents") == 0 and count(target, "deadlines") == 1


def test_active_jobs_keep_their_status(isolated_database, target):
    seed()
    migrate(isolated_database)
    statuses = [j.status for j in build_postgres_repositories().jobs.list_jobs(tenant_id="a")]
    assert sorted(statuses) == sorted(JobStatus)


def test_a_sent_alert_is_not_resent_after_migration(isolated_database, target):
    repos = build_sqlite_repositories(lambda: NOW)
    for ident in ("dl-sent", "dl-new"):
        repos.deadlines.upsert(ident, "module_x", "schema_x", "campo", ident, "2027-01-31", [30, 7])
    repos.recipients.add("email", "qualcuno@example.com")
    repos.alert_log.record("dl-sent", "2027-01-31", 7, "email", "qualcuno@example.com", "sent")
    migrate(isolated_database)
    ctx = dataclasses.replace(build_default_context(with_jobs=False), today=lambda: date(2027, 1, 26))
    assert type(ctx.repos.alert_log).__name__.startswith("Postgres")
    assert len(ctx.repos.deadlines.list_active()) == 2
    assert alerts.simulate_dispatch(ctx).stats["sent_email"] == 1      # only the one never sent


def test_the_command_line_runs_end_to_end(isolated_database, target):
    seed()
    assert cli.main(["--dry-run"]) == 0 and tables_present() == set()
    assert cli.main([]) == 0 and count(target, "documents") == 9
    assert cli.main([]) == 0 and count(target, "documents") == 9
