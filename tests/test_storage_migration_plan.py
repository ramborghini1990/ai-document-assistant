"""SQLite -> PostgreSQL migration, pure logic (ADR 0005): source checks, tenant rules and row classification."""
import json

import pytest

from app.storage import migration_plan as mp

STAMP = "2026-12-03T10:00:00.000000+00:00"
LEGACY_STAMP = "2026-11-01 08:30:00"
STATUSES = ("EXTRACTED", "EDITED", "CALCULATED", "UNCERTAIN", "MISSING")


def field(status="EXTRACTED", raw="1"):
    return {"raw_value": raw, "normalized_value": raw, "status": status}


def record_json(document_id="doc-1", status="EXTRACTED"):
    return json.dumps({"source_document": "a.pdf", "source_page": 1, "source_document_id": document_id,
                       "fields": {"campo": field(status)}, "warnings": []})


def snapshot(**overrides):
    """One consistent row per table, all owned by tenant `a`."""
    base = {
        "users": [{"id": "user-1", "created_at": LEGACY_STAMP}],
        "documents": [{"id": "doc-1", "tenant_id": "a", "user_id": "user-1", "filename": "a.pdf",
                       "uploaded_at": STAMP, "removed_at": None}],
        "document_pages": [{"tenant_id": "a", "document_id": "doc-1", "page_index": 0, "page_number": 1,
                            "text": "ciao", "extra_json": "{}"}],
        "extraction_results": [{"tenant_id": "a", "document_id": "doc-1", "schema_name": "schema_x",
                                "module_id": "module_x", "errors_json": None, "processed_json": None,
                                "saved_at": STAMP}],
        "extraction_records": [{"id": "rec-1", "tenant_id": "a", "document_id": "doc-1", "schema_name": "schema_x",
                                "position": 0, "record_key": "p1-r1", "source_page": 1,
                                "record_json": record_json()}],
        "review_events": [{"id": "ev-1", "tenant_id": "a", "document_id": "doc-1", "module_id": "module_x",
                           "schema_name": "schema_x", "record_key": "p1-r1", "source_page": 1, "field_name": "campo",
                           "old_json": json.dumps(field()), "new_json": json.dumps(field("EDITED", "2")),
                           "reviewer_id": "auditor", "reviewed_at": STAMP, "reason": None}],
        "deadlines": [{"id": "dl-1", "tenant_id": "a", "module_id": "module_x", "schema_name": "schema_x",
                       "field_name": "campo", "description": "scadenza", "due_date": "2027-01-31",
                       "thresholds": "[30, 7]", "source_document": "a.pdf", "source_page": 1,
                       "source_document_id": "doc-1", "active": 1, "created_at": LEGACY_STAMP}],
        "jobs": [{"id": "job-1", "tenant_id": "a", "kind": "k", "status": "succeeded", "requested_by": "user-1",
                  "params_json": "{}", "progress_done": 1, "progress_total": 1, "result_json": "{}",
                  "error_code": None, "error_message": None, "created_at": STAMP, "started_at": STAMP,
                  "heartbeat_at": STAMP, "finished_at": STAMP}],
        "company_profile": [{"tenant_id": "a", "company_name": "Azienda", "vat_number": "IT1", "address": None,
                             "rsga_name": "", "technical_director": "", "updated_at": LEGACY_STAMP}],
        "conversations": [{"id": "conv-1", "tenant_id": "a", "user_id": "user-1", "document_id": None,
                           "created_at": LEGACY_STAMP}],
        "messages": [{"id": "msg-1", "tenant_id": "a", "conversation_id": "conv-1", "role": "user",
                      "content": "domanda\x00", "created_at": LEGACY_STAMP}],
        "alert_recipients": [{"id": "rcp-1", "tenant_id": "a", "channel": "email", "address": "a@b.it", "active": 1}],
        "alert_log": [{"id": "log-1", "tenant_id": "a", "deadline_id": "dl-1", "due_date": "2027-01-31",
                       "threshold_days": 7, "channel": "email", "recipient": "a@b.it", "status": "sent",
                       "error": None, "sent_at": LEGACY_STAMP}],
        "alert_outbox": [{"id": "out-1", "tenant_id": "a", "deadline_id": "dl-1", "due_date": "2027-01-31",
                          "threshold_days": 7, "channel": "email", "recipient": "a@b.it", "status": "sent",
                          "claim_token": "tok-1", "claimed_at": STAMP, "attempts": 1, "last_error": None,
                          "created_at": STAMP, "updated_at": STAMP}],
        "kpi_snapshots": [{"tenant_id": "a", "month": "2026-11", "taken_on": "2026-11-30", "active_count": 3,
                           "overdue_count": 1, "due_soon_count": 2}],
        "model_usage": [{"tenant_id": "a", "period": "2026-11", "kind": "extraction", "used": 4}],
        "erasure_ledger": [{"id": "era-1", "tenant_id": "a", "subject_kind": "user", "alias": "erased:abc",
                            "requested_by": "admin", "erased_at": STAMP, "counts_json": "{\"documents\": 1}"}],
    }
    base.update(overrides)
    return base


def changed(table, **values):
    data = snapshot()
    data[table] = [{**data[table][0], **values}]
    return data


def plan(data=None):
    return mp.build_plan(snapshot() if data is None else data, "default")


def target_copy(source_plan):
    return {t: [dict(r) for r in rows] for t, rows in source_plan.rows.items()}


def codes(issues):
    return {(i.table, i.code) for i in issues}


# ----------------------------------------------------------------------------- shape
@pytest.mark.offline
def test_tables_are_ordered_parents_first():
    assert [t.name for t in mp.TABLES] == [
        "users", "documents", "document_pages", "extraction_results", "extraction_records", "review_events",
        "deadlines", "jobs", "company_profile", "conversations", "messages", "alert_recipients", "alert_log",
        "alert_outbox", "kpi_snapshots", "erasure_ledger", "model_usage"]


@pytest.mark.offline
def test_every_target_column_except_seq_is_copied():
    import re

    from app.storage.pg_schema import STATEMENTS

    for spec in mp.TABLES:
        (ddl,) = [s for s in STATEMENTS if s.startswith(f"CREATE TABLE IF NOT EXISTS {spec.name} (")]
        declared = set(re.findall(r"^  ([a-z_0-9]+) (?:TEXT|INTEGER|BIGINT|BOOLEAN|BYTEA)", ddl, re.M)) - {"seq"}
        stored = dict([mp.BYTEA_COLUMNS[spec.name]]) if spec.name in mp.BYTEA_COLUMNS else {}
        copied = {stored.get(c.name, c.name) for c in spec.columns}
        assert copied == declared, spec.name


@pytest.mark.offline
def test_document_chunks_is_the_only_table_the_migration_does_not_copy():
    """SQLite installs keep their vectors in Chroma, so there is no source table (ADR 0008). Any other new table must
    be added to the migration."""
    import re

    from app.storage.pg_schema import STATEMENTS

    created = {m.group(1) for s in STATEMENTS for m in [re.match(r"CREATE TABLE IF NOT EXISTS (\w+)", s)] if m}
    assert created - {t.name for t in mp.TABLES} == {"document_chunks"}


@pytest.mark.offline
def test_a_consistent_source_has_no_problem():
    built = plan()
    assert built.problems == () and built.warnings == ()
    assert [len(built.rows[t.name]) for t in mp.TABLES] == [1] * len(mp.TABLES)
    assert built.rows["deadlines"][0]["active"] is True
    assert built.rows["users"][0] == {"tenant_id": "a", "id": "user-1", "created_at": LEGACY_STAMP}


@pytest.mark.offline
@pytest.mark.parametrize("status", STATUSES)
def test_every_field_status_is_accepted_and_the_json_is_untouched(status):
    text = record_json(status=status)
    built = plan(changed("extraction_records", record_json=text))
    assert built.problems == () and built.rows["extraction_records"][0]["record_json"] == text


# ----------------------------------------------------------------------------- classification
@pytest.mark.offline
def test_a_missing_row_is_inserted_and_an_identical_row_is_skipped():
    built = plan()
    empty = mp.compare(built, {})
    assert empty.conflicts == () and all(len(empty.to_insert[t.name]) == 1 for t in mp.TABLES)
    same = mp.compare(built, target_copy(built))
    assert same.conflicts == () and all(not same.to_insert[t.name] for t in mp.TABLES)
    assert all(same.identical[t.name] == 1 for t in mp.TABLES)


@pytest.mark.offline
@pytest.mark.parametrize("table, column, value", [
    ("documents", "removed_at", STAMP), ("extraction_results", "saved_at", "later"),
    ("review_events", "reviewer_id", "someone"), ("deadlines", "active", False), ("jobs", "status", "failed")])
def test_a_differing_row_is_a_conflict_naming_columns_but_not_values(table, column, value):
    built = plan()
    target = target_copy(built)
    target[table][0][column] = value
    (conflict,) = mp.compare(built, target).conflicts
    assert (conflict.table, conflict.code, conflict.columns) == (table, "differs", (column,))
    assert str(value) not in repr(conflict)


@pytest.mark.offline
@pytest.mark.parametrize("table", ["documents", "extraction_results", "review_events", "deadlines", "jobs"])
def test_an_id_owned_by_another_tenant_is_a_conflict(table):
    built = plan()
    target = target_copy(built)
    target[table][0]["tenant_id"] = "intruder"
    (conflict,) = mp.compare(built, target).conflicts
    assert (conflict.table, conflict.code, conflict.columns) == (table, "other_tenant", ())
    assert "intruder" not in repr(conflict)


@pytest.mark.offline
@pytest.mark.parametrize("table, extra", [("document_pages", {"page_index": 1, "page_number": 2}),
                                          ("extraction_records", {"id": "rec-2", "position": 1})])
def test_an_extra_page_or_record_in_a_target_set_is_a_conflict(table, extra):
    built = plan()
    target = target_copy(built)
    target[table].append({**target[table][0], **extra})
    result = mp.compare(built, target)
    assert codes(result.conflicts) == {(table, "set_differs")} and not result.to_insert[table]


@pytest.mark.offline
def test_resaved_records_with_new_ids_are_a_conflict_and_are_not_merged():
    built = plan()
    target = target_copy(built)
    target["extraction_records"][0]["id"] = "rec-resaved"
    result = mp.compare(built, target)
    assert codes(result.conflicts) == {("extraction_records", "set_differs")}
    assert not result.to_insert["extraction_records"]


@pytest.mark.offline
def test_pages_in_the_target_for_a_document_without_source_pages_are_a_conflict():
    built = plan(snapshot(document_pages=[]))
    target = target_copy(plan())
    assert codes(mp.compare(built, target).conflicts) == {("document_pages", "set_differs")}


@pytest.mark.offline
def test_a_record_id_already_used_elsewhere_in_the_target_is_a_conflict():
    built = plan()
    target = target_copy(built)
    target["extraction_records"][0]["document_id"] = "doc-other"
    result = mp.compare(built, target)
    assert ("extraction_records", "id_in_use") in codes(result.conflicts)


@pytest.mark.offline
def test_an_existing_user_with_another_creation_time_is_only_a_warning():
    built = plan()
    target = target_copy(built)
    target["users"][0]["created_at"] = "2020-01-01T00:00:00.000000+00:00"
    result = mp.compare(built, target)
    assert result.conflicts == () and result.identical["users"] == 1
    assert codes(result.warnings) == {("users", "created_at_differs")}


@pytest.mark.offline
def test_a_user_warning_names_the_source_row_even_after_a_user_with_two_tenants():
    data = snapshot()
    data["users"] = data["users"] + [{"id": "user-2", "created_at": LEGACY_STAMP}]
    data["jobs"] = [{**data["jobs"][0], "tenant_id": "b"}]              # user-1 now has one target row per tenant
    built = plan(data)
    target = target_copy(built)
    next(r for r in target["users"] if r["id"] == "user-2")["created_at"] = STAMP
    (warning,) = mp.compare(built, target).warnings
    assert warning.key == "row 2"


# ----------------------------------------------------------------------------- never guess
@pytest.mark.offline
@pytest.mark.parametrize("table", ["documents", "deadlines"])
@pytest.mark.parametrize("value, code", [(None, "missing_tenant"), ("  ", "blank_tenant")])
def test_a_null_tenant_blocks_and_is_never_defaulted(table, value, code):
    built = plan(changed(table, tenant_id=value))
    assert (table, code) in codes(built.problems)
    assert all(r["tenant_id"] != "default" for r in built.rows[table])


@pytest.mark.offline
@pytest.mark.parametrize("table", ["document_pages", "extraction_results", "extraction_records", "review_events"])
def test_a_child_with_another_tenant_than_its_parent_blocks(table):
    assert (table, "tenant_mismatch") in codes(plan(changed(table, tenant_id="b")).problems)


@pytest.mark.offline
@pytest.mark.parametrize("table, values, code", [
    ("document_pages", {"document_id": "ghost"}, "orphan"),
    ("extraction_results", {"document_id": "ghost"}, "orphan"),
    ("extraction_records", {"schema_name": "ghost"}, "orphan"),
    ("review_events", {"document_id": "ghost"}, "orphan"),
    ("documents", {"user_id": "ghost"}, "user_missing")])
def test_an_orphan_child_or_a_document_without_its_user_blocks(table, values, code):
    assert (table, code) in codes(plan(changed(table, **values)).problems)


@pytest.mark.offline
@pytest.mark.parametrize("table, column", [("documents", "filename"), ("review_events", "reason"),
                                           ("jobs", "error_message"), ("deadlines", "description")])
def test_nul_outside_page_text_blocks(table, column):
    (problem,) = plan(changed(table, **{column: "a\x00b"})).problems
    assert (problem.table, problem.code, problem.columns) == (table, "nul_character", (column,))


@pytest.mark.offline
def test_nul_in_page_text_is_kept():
    built = plan(changed("document_pages", text="a\x00b"))
    assert built.problems == () and built.rows["document_pages"][0]["text"] == "a\x00b"


@pytest.mark.offline
@pytest.mark.parametrize("table, column, value, code", [
    ("deadlines", "source_page", "3", "wrong_type"), ("deadlines", "active", 2, "wrong_type"),
    ("deadlines", "active", "1", "wrong_type"), ("documents", "filename", b"x", "wrong_type"),
    ("documents", "uploaded_at", None, "missing_value"), ("users", "created_at", None, "missing_value"),
    ("jobs", "progress_done", 1.5, "wrong_type"), ("document_pages", "page_index", 2 ** 31, "out_of_range"),
    ("extraction_records", "position", True, "wrong_type")])
def test_a_wrong_storage_type_or_active_value_blocks(table, column, value, code):
    assert (table, code) in codes(plan(changed(table, **{column: value})).problems)


@pytest.mark.offline
@pytest.mark.parametrize("table, column, value", [
    ("extraction_records", "record_json", record_json(status="GUESSED")),
    ("review_events", "new_json", json.dumps(field("GUESSED"))),
    ("jobs", "status", "paused"),
    ("deadlines", "thresholds", '["30"]'),
    ("jobs", "params_json", "[]"),
    ("extraction_results", "errors_json", "[]"),
    ("extraction_results", "processed_json", "{}"),
    ("document_pages", "extra_json", "[]")])
def test_an_unknown_field_status_job_status_or_shape_blocks(table, column, value):
    (problem,) = plan(changed(table, **{column: value})).problems
    assert (problem.table, problem.code, problem.columns) == (table, "invalid_content", (column,))


@pytest.mark.offline
@pytest.mark.parametrize("table, column, key", [
    ("extraction_records", "record_json", "rec-1"), ("review_events", "old_json", "ev-1"),
    ("jobs", "result_json", "job-1"), ("deadlines", "thresholds", "dl-1")])
def test_corrupt_json_blocks_and_names_the_row(table, column, key):
    (problem,) = plan(changed(table, **{column: "{secret"})).problems
    assert (problem.table, problem.key, problem.code, problem.columns) == (table, key, "invalid_json", (column,))
    assert "secret" not in repr(problem)


@pytest.mark.offline
@pytest.mark.parametrize("document_id", ["doc-9", None])
def test_a_record_carrying_another_document_id_blocks(document_id):
    built = plan(changed("extraction_records", record_json=record_json(document_id)))
    assert codes(built.problems) == {("extraction_records", "other_document_id")}


@pytest.mark.offline
def test_a_null_source_document_id_is_never_resolved_by_filename():
    built = plan(changed("deadlines", source_document_id=None, source_document="a.pdf"))
    assert built.problems == () and built.rows["deadlines"][0]["source_document_id"] is None


@pytest.mark.offline
def test_a_deadline_linked_to_a_document_of_another_tenant_blocks():
    data = changed("deadlines", tenant_id="b")                          # doc-1 belongs to tenant `a`
    data["alert_log"] = data["alert_outbox"] = []
    built = plan(data)
    (problem,) = built.problems
    assert (problem.table, problem.key, problem.code, problem.columns) == (
        "deadlines", "dl-1", "tenant_mismatch", ("source_document_id",))
    assert built.rows["deadlines"] == ()


@pytest.mark.offline
def test_a_deadline_linked_to_a_missing_document_is_copied_as_stored():
    data = changed("deadlines", tenant_id="b", source_document_id="gone")
    data["alert_log"] = data["alert_outbox"] = []
    built = plan(data)
    assert built.problems == () and built.rows["deadlines"][0]["source_document_id"] == "gone"


@pytest.mark.offline
def test_a_non_iso_due_date_is_reported_and_left_unchanged():
    built = plan(changed("deadlines", due_date="31/01/2027"))
    assert built.problems == () and codes(built.warnings) == {("deadlines", "due_date_not_iso")}
    assert built.rows["deadlines"][0]["due_date"] == "31/01/2027"


@pytest.mark.offline
@pytest.mark.parametrize("status", ["queued", "running"])
def test_active_jobs_are_copied_unchanged_and_counted(status):
    built = plan(changed("jobs", status=status))
    assert built.problems == () and built.active_jobs == 1 and built.rows["jobs"][0]["status"] == status


# ----------------------------------------------------------------------------- users and tenants
@pytest.mark.offline
def test_a_user_gets_one_row_per_evidenced_tenant():
    data = snapshot()
    data["jobs"] = [{**data["jobs"][0], "tenant_id": "b"}]
    built = plan(data)
    assert [(r["tenant_id"], r["id"]) for r in built.rows["users"]] == [("a", "user-1"), ("b", "user-1")]
    assert built.users_without_activity == 0


@pytest.mark.offline
def test_a_user_without_documents_or_jobs_goes_to_the_default_tenant_and_is_counted():
    data = snapshot()
    data["users"] = data["users"] + [{"id": "idle", "created_at": LEGACY_STAMP}]
    built = mp.build_plan(data, "acme")
    assert ("acme", "idle") in [(r["tenant_id"], r["id"]) for r in built.rows["users"]]
    assert built.users_without_activity == 1 and built.problems == ()


@pytest.mark.offline
def test_a_requester_that_is_no_user_gets_no_user_row():
    built = plan(changed("jobs", requested_by="cron"))
    assert [r["id"] for r in built.rows["users"]] == ["user-1"]


@pytest.mark.offline
def test_user_problems_do_not_expose_the_caller_supplied_user_id():
    built = plan(snapshot(users=[{"id": "mario@example.com", "created_at": None}], documents=[], document_pages=[],
                          extraction_results=[], extraction_records=[], review_events=[], jobs=[]))
    assert built.problems and "mario" not in repr(built.problems)


# ----------------------------------------------------------------------------- the once installation-wide tables
@pytest.mark.offline
@pytest.mark.parametrize("table", ["company_profile", "conversations", "messages", "alert_recipients", "alert_log",
                                   "alert_outbox"])
@pytest.mark.parametrize("tenant,code", [(None, "missing_tenant"), ("  ", "blank_tenant")])
def test_a_row_without_a_tenant_blocks(table, tenant, code):
    assert (table, code) in codes(plan(changed(table, tenant_id=tenant)).problems)


@pytest.mark.offline
def test_a_differing_target_profile_is_a_conflict():
    built = plan()
    target = target_copy(built)
    target["company_profile"][0]["company_name"] = "Altra"
    found = mp.compare(built, target)
    assert [(i.table, i.key, i.code, i.columns) for i in found.conflicts] == [
        ("company_profile", "a", "differs", ("company_name",))]
    assert mp.lookup(built, "company_profile").ids == ("a",)


@pytest.mark.offline
@pytest.mark.parametrize("data,expected", [
    (changed("messages", conversation_id="sparita"), ("messages", "orphan")),
    (changed("messages", tenant_id="b"), ("messages", "tenant_mismatch")),
    (changed("conversations", user_id="nessuno"), ("conversations", "user_missing"))])
def test_a_conversation_or_message_without_its_parent_blocks(data, expected):
    assert expected in codes(plan(data).problems)


@pytest.mark.offline
def test_a_conversation_linked_to_another_tenants_document_blocks():
    data = changed("conversations", tenant_id="b", document_id="doc-1")
    data["messages"] = []
    assert ("conversations", "tenant_mismatch") in codes(plan(data).problems)
    assert plan(changed("conversations", document_id="mai-esistito")).problems == ()     # legacy link, copied as stored


@pytest.mark.offline
def test_a_conversation_only_user_gets_that_tenant():
    data = changed("conversations", tenant_id="b", user_id="user-2")
    data["messages"] = [{**data["messages"][0], "tenant_id": "b"}]
    data["users"] = [*data["users"], {"id": "user-2", "created_at": LEGACY_STAMP}]
    built = plan(data)
    assert built.problems == () and built.users_without_activity == 0
    assert [u["tenant_id"] for u in built.rows["users"] if u["id"] == "user-2"] == ["b"]


@pytest.mark.offline
def test_a_recipient_flag_becomes_a_boolean_and_an_overdue_threshold_is_kept():
    built = plan(changed("alert_log", threshold_days=-1))
    assert built.problems == () and built.rows["alert_log"][0]["threshold_days"] == -1
    assert built.rows["alert_recipients"][0]["active"] is True


@pytest.mark.offline
def test_a_log_entry_naming_another_tenants_deadline_blocks():
    (problem,) = plan(changed("alert_log", tenant_id="b")).problems                 # dl-1 belongs to tenant `a`
    assert (problem.table, problem.key, problem.code, problem.columns) == (
        "alert_log", "log-1", "tenant_mismatch", ("deadline_id",))
    assert plan(changed("alert_log", tenant_id="b", deadline_id="sparita")).problems == ()   # kept as stored


@pytest.mark.offline
@pytest.mark.parametrize("table", ["alert_recipients", "alert_log", "alert_outbox"])
def test_an_alert_row_already_in_the_target_under_another_id_is_a_conflict(table):
    built = plan()
    target = target_copy(built)
    target[table][0]["id"] = "altro"
    found = mp.compare(built, target)
    (conflict,) = found.conflicts
    assert (conflict.table, conflict.code) == (table, "already_stored") and "a@b.it" not in repr(conflict)


@pytest.mark.offline
def test_a_delivery_of_another_tenants_deadline_or_in_an_unknown_state_blocks():
    assert ("alert_outbox", "tenant_mismatch") in codes(plan(changed("alert_outbox", tenant_id="b")).problems)
    assert codes(plan(changed("alert_outbox", status="queued")).problems) == {("alert_outbox", "invalid_content")}


@pytest.mark.offline
@pytest.mark.parametrize("status", ["pending", "sending", "unknown"])
def test_an_unsettled_delivery_is_copied_as_stored(status):
    """Dropping it would let the message go out again after the cut-over."""
    built = plan(changed("alert_outbox", status=status))
    assert built.problems == () and built.rows["alert_outbox"][0]["status"] == status


@pytest.mark.offline
def test_a_failed_attempt_in_the_target_is_not_a_duplicate():
    built = plan(changed("alert_log", status="failed"))
    target = target_copy(built)
    target["alert_log"][0]["id"] = "altro"
    assert mp.compare(built, target).conflicts == ()


@pytest.mark.offline
def test_the_alert_lookups_also_ask_for_rows_that_would_collide():
    built = plan()
    recipients, log = mp.lookup(built, "alert_recipients"), mp.lookup(built, "alert_log")
    assert (recipients.ids, recipients.scope) == (("rcp-1",), ("a",))
    assert (log.ids, log.scope) == (("log-1",), ("dl-1",))
    outbox = mp.lookup(built, "alert_outbox")
    assert (outbox.ids, outbox.scope) == (("out-1",), ("dl-1",))


@pytest.mark.offline
@pytest.mark.parametrize("table", [t.name for t in mp.TABLES])
def test_a_lookup_names_every_tenant_of_the_source(table):
    """The target is read one tenant at a time (ADR 0010), for every table the tenants of the whole source: a row of one
    of them that holds a source id must be seen, whichever table the source row is in."""
    data = snapshot()
    data["jobs"].append({**data["jobs"][0], "id": "job-2", "tenant_id": "b"})            # a tenant with one job only
    built = plan(data)
    assert built.problems == () and mp.lookup(built, table).tenants == ("a", "b")
