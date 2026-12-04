"""DeadlineRepository (SQLite): tenant-scoped deadlines with the same semantics as `app.alerts.store`."""
import json
from datetime import date

import pytest

from alerts_support import log_alert, was_sent
from app.alerts import store
from app.alerts.scanner import scan_deadlines
from app.database.database import create_user, init_db
from app.storage.connection import connection
from app.storage.errors import DeadlineIdConflict
from app.storage.sqlite_deadlines import SqliteDeadlineRepository
from app.storage.sqlite_documents import SqliteDocumentRepository

DOC_A, DOC_B = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def repo():
    return SqliteDeadlineRepository()


def _up(repo, deadline_id, due="2027-01-31", doc_id=DOC_A, tenant="t1", name="a.pdf", thresholds=(30, 7), **kw):
    repo.upsert(deadline_id, "mod_a", "sch_a", "fld", f"descrizione {deadline_id}", due, list(thresholds),
                source_document=name, source_page=1, source_document_id=doc_id, tenant_id=tenant, **kw)


def _active_ids(repo, tenant="t1"):
    return [d.deadline_id for d in repo.list_active(tenant_id=tenant)]


def _scalar(sql, params=()):
    with connection() as conn:
        return conn.execute(sql, params).fetchone()[0]


# ----------------------------------------------------------------------------- parity with the legacy store
@pytest.mark.offline
def test_upsert_and_list_match_the_legacy_store_for_the_same_operations(repo, isolated_database, monkeypatch, tmp_path):
    ops = [
        ("dl-3", "2027-03-01", DOC_A, "a.pdf", [30, 7]),
        ("dl-1", "2027-01-15", DOC_A, "a.pdf", [60, 30, 7]),
        ("dl-2", "2027-02-10", DOC_B, "b.pdf", [14]),
        ("dl-1", "2027-01-20", DOC_A, "a.pdf", [10]),         # same id again: due date and thresholds are updated
        ("dl-4", "2027-04-01", DOC_B, "b.pdf", [30]),
    ]

    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "legacy.db"))
    init_db()
    store.ensure_alert_tables()
    for dl_id, due, doc_id, name, thr in ops:
        store.upsert_deadline(dl_id, "mod_a", "sch_a", "fld", f"d {dl_id}", due, thr, name, 1, doc_id)
    store.deactivate_missing_deadlines({"dl-2"}, [], document_ids=[DOC_B])      # dl-4 goes, dl-2 stays
    store.deactivate_deadlines_for_document(document_id=DOC_A)                  # dl-1, dl-3 go
    store.upsert_deadline("dl-3", "mod_a", "sch_a", "fld", "d dl-3", "2027-05-05", [5], "a.pdf", 1, DOC_A)  # back
    legacy = [(r["id"], r["due_date"], json.loads(r["thresholds"]), r["source_document"], r["source_page"],
               r["source_document_id"], r["description"], bool(r["active"])) for r in store.get_active_deadlines()]

    monkeypatch.setenv("ASSISTANT_DB_PATH", isolated_database)
    for dl_id, due, doc_id, name, thr in ops:
        repo.upsert(dl_id, "mod_a", "sch_a", "fld", f"d {dl_id}", due, thr, source_document=name, source_page=1,
                    source_document_id=doc_id, tenant_id="t1")
    repo.deactivate_missing({"dl-2"}, [DOC_B], tenant_id="t1")
    repo.deactivate_for_document(DOC_A, tenant_id="t1")
    repo.upsert("dl-3", "mod_a", "sch_a", "fld", "d dl-3", "2027-05-05", [5], source_document="a.pdf",
                source_page=1, source_document_id=DOC_A, tenant_id="t1")
    new = [(d.deadline_id, d.due_date, list(d.thresholds), d.source_document, d.source_page,
            d.source_document_id, d.description, d.active) for d in repo.list_active(tenant_id="t1")]

    assert new == legacy and [r[0] for r in new] == ["dl-2", "dl-3"]


@pytest.mark.offline
def test_upsert_is_idempotent_updates_fields_and_reactivates(repo):
    _up(repo, "dl-1", due="2027-01-31", thresholds=(30, 7))
    repo.deactivate_for_document(DOC_A, tenant_id="t1")
    assert _active_ids(repo) == []
    repo.upsert("dl-1", "OTHER", "OTHER", "OTHER", "nuova descrizione", "2027-02-28", [14], tenant_id="t1")
    (row,) = repo.list_active(tenant_id="t1")
    # like the legacy store: due date, description and thresholds change, identity columns do not
    assert (row.due_date, row.description, row.thresholds, row.active) == ("2027-02-28", "nuova descrizione", (14,), True)
    assert (row.module_id, row.schema_name, row.field_name, row.source_document_id) == ("mod_a", "sch_a", "fld", DOC_A)


@pytest.mark.offline
def test_stored_deadline_carries_tenant_and_metadata(repo):
    _up(repo, "dl-1", thresholds=(60, 30, 7))
    (row,) = repo.list_active(tenant_id="t1")
    assert row.tenant_id == "t1" and row.thresholds == (60, 30, 7) and row.created_at
    assert (row.source_document, row.source_page, row.source_document_id) == ("a.pdf", 1, DOC_A)


@pytest.mark.offline
def test_source_document_id_is_optional_and_stays_null_never_guessed(repo):
    repo.upsert("dl-1", "mod_a", "sch_a", "fld", "legacy-style", "2027-01-31", [7], source_document="a.pdf",
                tenant_id="t1")
    (row,) = repo.list_active(tenant_id="t1")
    assert row.source_document_id is None
    assert repo.deactivate_for_document(DOC_A, tenant_id="t1") == 0       # the name is never used to match
    assert _active_ids(repo) == ["dl-1"]


# ----------------------------------------------------------------------------- tenant isolation
@pytest.mark.offline
def test_upsert_id_owned_by_other_tenant_raises_conflict_and_leaves_the_row(repo):
    _up(repo, "dl-1", due="2027-01-31", tenant="t1")
    with pytest.raises(DeadlineIdConflict):
        _up(repo, "dl-1", due="2030-01-01", tenant="t2")
    (row,) = repo.list_active(tenant_id="t1")
    assert row.due_date == "2027-01-31"
    assert repo.list_active(tenant_id="t2") == []


@pytest.mark.offline
def test_upsert_over_a_legacy_row_without_tenant_conflicts(repo):
    store.upsert_deadline("dl-legacy", "m", "s", "f", "d", "2027-01-31", [7])       # written after the migration
    assert _scalar("SELECT tenant_id FROM deadlines WHERE id = 'dl-legacy'") is None
    with pytest.raises(DeadlineIdConflict):
        _up(repo, "dl-legacy", tenant="t1")
    assert repo.list_active(tenant_id="t1") == []


@pytest.mark.offline
def test_list_active_is_tenant_scoped_and_ordered_by_due_date(repo):
    _up(repo, "dl-b", due="2027-03-01", tenant="t1")
    _up(repo, "dl-a", due="2027-01-01", tenant="t1")
    _up(repo, "dl-x", due="2026-12-31", tenant="t2")
    assert _active_ids(repo, "t1") == ["dl-a", "dl-b"]
    assert _active_ids(repo, "t2") == ["dl-x"]
    assert _active_ids(repo, "t3") == []


@pytest.mark.offline
def test_legacy_rows_without_tenant_are_invisible(repo):
    store.upsert_deadline("dl-legacy", "m", "s", "f", "d", "2027-01-31", [7])
    assert repo.list_active() == []


@pytest.mark.offline
def test_tenant_defaults_and_blank_tenant_rejected(repo, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    repo.upsert("dl-1", "m", "s", "f", "d", "2027-01-31", [7], source_document_id=DOC_A)
    assert [d.tenant_id for d in repo.list_active()] == ["acme"]
    for call in (lambda: repo.list_active(tenant_id=""), lambda: repo.deactivate_all(tenant_id=" "),
                 lambda: repo.deactivate_for_document(DOC_A, tenant_id="")):
        with pytest.raises(ValueError, match="tenant_id"):
            call()
    assert _active_ids(repo, "acme") == ["dl-1"]


# ----------------------------------------------------------------------------- deactivation
@pytest.mark.offline
def test_deactivate_for_document_by_id_only_a_same_named_upload_stays(repo):
    _up(repo, "dl-1", doc_id=DOC_A, name="fattura.pdf")
    _up(repo, "dl-2", doc_id=DOC_B, name="fattura.pdf")
    assert repo.deactivate_for_document(DOC_A, tenant_id="t1") == 1
    assert _active_ids(repo) == ["dl-2"]
    assert repo.deactivate_for_document(DOC_A, tenant_id="t1") == 0           # already inactive


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "  ", None])
def test_deactivate_for_document_blank_id_raises_and_touches_nothing(repo, bad):
    _up(repo, "dl-1")
    with pytest.raises(ValueError, match="document_id"):
        repo.deactivate_for_document(bad, tenant_id="t1")
    assert _active_ids(repo) == ["dl-1"]


@pytest.mark.offline
def test_deactivate_for_document_other_tenant_untouched(repo):
    _up(repo, "dl-1", doc_id=DOC_A, tenant="t1")
    assert repo.deactivate_for_document(DOC_A, tenant_id="t2") == 0
    assert _active_ids(repo, "t1") == ["dl-1"]


@pytest.mark.offline
def test_deactivate_missing_empty_ids_deactivates_nothing(repo):
    _up(repo, "dl-1", doc_id=DOC_A, name="a.pdf")
    _up(repo, "dl-2", doc_id=None, name="a.pdf")
    assert repo.deactivate_missing({"dl-1"}, [], tenant_id="t1") == 0
    assert repo.deactivate_missing(set(), [], tenant_id="t1") == 0
    assert sorted(_active_ids(repo)) == ["dl-1", "dl-2"]


@pytest.mark.offline
def test_deactivate_missing_keeps_listed_ids_and_other_documents(repo):
    _up(repo, "dl-1", doc_id=DOC_A)
    _up(repo, "dl-2", doc_id=DOC_A)
    _up(repo, "dl-3", doc_id=DOC_B)
    assert repo.deactivate_missing({"dl-1"}, [DOC_A], tenant_id="t1") == 1
    assert sorted(_active_ids(repo)) == ["dl-1", "dl-3"]
    assert repo.deactivate_missing(set(), [DOC_A], tenant_id="t1") == 1       # nothing to keep: the document's rest goes
    assert _active_ids(repo) == ["dl-3"]


@pytest.mark.offline
def test_deactivate_missing_is_tenant_scoped(repo):
    _up(repo, "dl-1", doc_id=DOC_A, tenant="t1")
    _up(repo, "dl-2", doc_id=DOC_B, tenant="t2")
    assert repo.deactivate_missing(set(), [DOC_A, DOC_B], tenant_id="t1") == 1
    assert _active_ids(repo, "t2") == ["dl-2"]


@pytest.mark.offline
@pytest.mark.parametrize("bad", [[""], [None], "not-a-list"])
def test_deactivate_missing_rejects_malformed_document_ids(repo, bad):
    _up(repo, "dl-1")
    with pytest.raises(ValueError, match="document_ids"):
        repo.deactivate_missing(set(), bad, tenant_id="t1")
    assert _active_ids(repo) == ["dl-1"]


@pytest.mark.offline
def test_deactivate_all_is_tenant_scoped_and_alert_log_is_untouched(repo):
    _up(repo, "dl-1", tenant="t1")
    _up(repo, "dl-2", tenant="t2")
    log_alert("dl-1", "2027-01-31", 30, "email", "a@b.it", "sent", tenant_id="t1")
    assert repo.deactivate_all(tenant_id="t1") == 1
    assert _active_ids(repo, "t1") == [] and _active_ids(repo, "t2") == ["dl-2"]
    assert was_sent("dl-1", "2027-01-31", 30, "email", "a@b.it", tenant_id="t1")           # audit history kept
    assert _scalar("SELECT COUNT(*) FROM deadlines") == 2                                  # soft delete only


# ----------------------------------------------------------------------------- input validation
@pytest.mark.offline
@pytest.mark.parametrize("over, match", [
    (dict(deadline_id=""), "deadline_id"),
    (dict(module_id=" "), "module_id"),
    (dict(schema_name=None), "schema_name"),
    (dict(field_name=""), "field_name"),
    (dict(description=""), "description"),
    (dict(due_date="31/01/2027"), "due_date"),
    (dict(due_date="2027-02-30"), "due_date"),
    (dict(due_date=date(2027, 1, 31)), "due_date"),
    (dict(thresholds="30,7"), "thresholds"),
    (dict(thresholds=[30, "7"]), "thresholds"),
    (dict(thresholds=[True]), "thresholds"),
    (dict(thresholds=[-1]), "thresholds"),
    (dict(source_document_id=" "), "source_document_id"),
    (dict(source_page="1"), "source_page"),
    (dict(source_page=True), "source_page"),
])
def test_upsert_rejects_malformed_input_and_writes_nothing(repo, over, match):
    args = dict(deadline_id="dl-1", module_id="m", schema_name="s", field_name="f", description="d",
                due_date="2027-01-31", thresholds=[7], tenant_id="t1")
    args.update(over)
    with pytest.raises(ValueError, match=match):
        repo.upsert(**args)
    assert _scalar("SELECT COUNT(*) FROM deadlines") == 0


# ----------------------------------------------------------------------------- cooperation with the rest
@pytest.mark.offline
def test_repo_written_deadline_is_visible_to_the_legacy_scanner_unchanged(repo):
    _up(repo, "dl-1", due="2027-01-31", thresholds=(30, 7))
    alerts = scan_deadlines(store.get_active_deadlines(), today=date(2027, 1, 20))
    assert [(a.deadline_id, a.days_left, a.threshold, a.source) for a in alerts] == [("dl-1", 11, 30, "a.pdf p.1")]


@pytest.mark.offline
def test_document_removal_composition_leaves_no_active_deadline(repo):
    docs = SqliteDocumentRepository()
    doc = docs.add(create_user(), "a.pdf", tenant_id="t1")
    _up(repo, "dl-1", doc_id=doc.document_id)
    _up(repo, "dl-2", doc_id=DOC_B)
    docs.mark_removed(doc.document_id, tenant_id="t1")
    repo.deactivate_for_document(doc.document_id, tenant_id="t1")
    assert _active_ids(repo) == ["dl-2"]


@pytest.mark.offline
def test_a_legacy_row_without_a_tenant_counts_as_not_visible():
    from app.alerts.store import upsert_deadline
    from app.storage.sqlite_deadlines import SqliteDeadlineRepository

    upsert_deadline("legacy", "m", "s", "f", "d", "2027-01-31", [30])            # no tenant until the next stamp
    repo = SqliteDeadlineRepository()
    assert repo.list_active() == [] and repo.count_active_other_tenants() == 1
