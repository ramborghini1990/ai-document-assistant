"""SQLite `PrivacyRepository` (ADR 0020): export, erasure, tenant isolation and the immutable audit trail."""
import sqlite3

import pytest

from app.domain.alerts import AlertKey, DeliveryState
from app.storage.connection import connection
from app.storage.errors import ErasureBlocked, NotFound
from app.storage.factory import build_sqlite_repositories
from privacy_support import NOW, alias_for, nonce_alias, reviewers, seed_recipient, seed_user


@pytest.fixture
def repos():
    return build_sqlite_repositories(lambda: NOW)


def _rows(sql, *params):
    with connection() as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def _events_snapshot():
    return _rows("SELECT * FROM review_events ORDER BY rowid")


# ----------------------------------------------------------------------------- user: export
@pytest.mark.offline
def test_export_returns_only_this_tenants_rows(repos):
    seed_user(repos, "a", "ana")
    seed_user(repos, "b", "ana", documents=2)                       # the same subject string in another tenant
    sections = repos.privacy.user_footprint("ana", tenant_id="a").sections
    assert [len(sections[n]) for n in ("documents", "conversations", "messages", "review_events", "jobs")] == [
        1, 1, 2, 1, 1]
    assert {d["filename"] for d in sections["documents"]} == {"ana-0.pdf"}
    assert all("testo" in m["content"] for m in sections["messages"])


@pytest.mark.offline
def test_export_of_an_unknown_subject_is_empty_and_changes_nothing(repos):
    seed_user(repos, "a", "ana")
    before = _rows("SELECT * FROM documents")
    assert repos.privacy.user_footprint("nobody", tenant_id="a").is_empty()
    assert repos.privacy.user_footprint("ana", tenant_id="other").is_empty()
    assert _rows("SELECT * FROM documents") == before


@pytest.mark.offline
def test_the_footprint_never_exposes_a_claim_token(repos):
    seed_recipient(repos)
    sections = repos.privacy.recipient_footprint("email", "mario@example.org", tenant_id="a").sections
    assert sections["alert_outbox"] and all("claim_token" not in row for row in sections["alert_outbox"])


# ----------------------------------------------------------------------------- user: erase
@pytest.mark.offline
def test_erase_user_deletes_conversations_and_messages(repos):
    seed_user(repos, "a", "ana")
    seed_user(repos, "a", "bea")
    entry = repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert entry.counts["conversations"] == 1 and entry.counts["messages"] == 2
    assert [r["user_id"] for r in _rows("SELECT user_id FROM conversations")] == ["bea"]
    assert len(_rows("SELECT id FROM messages")) == 2                  # bea's only


@pytest.mark.offline
def test_erase_user_repoints_documents_and_jobs_to_the_alias(repos):
    ids = seed_user(repos, "a", "ana")
    repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert [r["user_id"] for r in _rows("SELECT user_id FROM documents")] == ["erased:ana"]
    assert [r["requested_by"] for r in _rows("SELECT requested_by FROM jobs")] == ["erased:ana"]
    assert repos.documents.get(ids["documents"][0], tenant_id="a").user_id == "erased:ana"
    assert _rows("SELECT id FROM users WHERE id = 'ana'") == []        # nothing refers to it any more
    assert _rows("SELECT id FROM users WHERE id = 'erased:ana'") != []


@pytest.mark.offline
def test_erase_user_keeps_a_shared_users_row_while_another_tenant_uses_it(repos):
    seed_user(repos, "a", "ana")
    seed_user(repos, "b", "ana")                                       # the legacy `users` table has no tenant
    entry = repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert entry.counts["users"] == 0
    assert _rows("SELECT id FROM users WHERE id = 'ana'") != []
    assert [d["filename"] for d in repos.privacy.user_footprint("ana", tenant_id="b").sections["documents"]] == [
        "ana-0.pdf"]
    assert len(repos.privacy.user_footprint("ana", tenant_id="b").sections["messages"]) == 2


@pytest.mark.offline
def test_erase_user_leaves_review_events_byte_identical(repos):
    ids = seed_user(repos, "a", "ana", events=3)
    before = _events_snapshot()
    entry = repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert _events_snapshot() == before
    assert entry.counts["retained_review_events"] == 3
    assert {r[1] for r in reviewers(repos, ids["documents"][0])} == {"ana"}      # raw, stored as written


@pytest.mark.offline
def test_the_audit_trail_still_refuses_update_and_delete_after_an_erasure(repos):
    seed_user(repos, "a", "ana")
    repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    with connection() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE review_events SET reviewer_id = 'x'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM review_events")


@pytest.mark.offline
def test_erase_user_of_another_tenant_is_not_found_and_changes_nothing(repos):
    seed_user(repos, "a", "ana")
    before = {t: _rows(f"SELECT * FROM {t}") for t in ("documents", "conversations", "messages", "jobs", "users")}
    with pytest.raises(NotFound):
        repos.privacy.erase_user("ana", alias_for=alias_for(), requested_by="admin", tenant_id="other")
    assert {t: _rows(f"SELECT * FROM {t}") for t in before} == before
    assert _rows("SELECT * FROM erasure_ledger") == []


@pytest.mark.offline
def test_erase_user_not_found_message_is_fixed_and_names_no_subject(repos):
    seed_user(repos, "tenant-alfa", "ana")
    for subject, tenant in (("ana.rossi@azienda.example", "tenant-alfa"), ("ana", "tenant-beta")):    # unknown, foreign
        with pytest.raises(NotFound) as caught:
            repos.privacy.erase_user(subject, alias_for=alias_for(), requested_by="admin", tenant_id=tenant)
        assert str(caught.value) == "user not found"


@pytest.mark.offline
def test_erase_user_is_blocked_by_a_queued_or_running_job(repos):
    seed_user(repos, "a", "ana", jobs=0)
    queued = repos.jobs.create("kind", "ana", {}, tenant_id="a")
    before = _rows("SELECT * FROM jobs")
    with pytest.raises(ErasureBlocked):
        repos.privacy.erase_user("ana", alias_for=alias_for(), requested_by="admin", tenant_id="a")
    repos.jobs.claim_running(queued.job_id, tenant_id="a")
    with pytest.raises(ErasureBlocked):
        repos.privacy.erase_user("ana", alias_for=alias_for(), requested_by="admin", tenant_id="a")
    assert _rows("SELECT * FROM conversations") != [] and _rows("SELECT * FROM erasure_ledger") == []
    assert [j["requested_by"] for j in _rows("SELECT requested_by FROM jobs")] == ["ana"]
    assert before[0]["requested_by"] == "ana"


@pytest.mark.offline
def test_erase_user_is_atomic_when_the_ledger_cannot_be_written(repos, monkeypatch):
    seed_user(repos, "a", "ana")
    with connection() as conn:
        conn.execute("DROP TABLE erasure_ledger")
    before = {t: _rows(f"SELECT * FROM {t}") for t in ("documents", "conversations", "messages", "jobs")}
    with pytest.raises(sqlite3.OperationalError):
        repos.privacy.erase_user("ana", alias_for=alias_for(), requested_by="admin", tenant_id="a")
    assert {t: _rows(f"SELECT * FROM {t}") for t in before} == before


@pytest.mark.offline
def test_a_second_erasure_after_everything_is_gone_is_not_found(repos):
    seed_user(repos, "a", "ana", events=0)
    repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    with pytest.raises(NotFound):
        repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert len(_rows("SELECT * FROM erasure_ledger")) == 1


@pytest.mark.offline
def test_a_second_erasure_while_audit_rows_remain_is_a_harmless_repeat(repos):
    seed_user(repos, "a", "ana", events=2)
    repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    again = repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert again.counts["documents"] == 0 and again.counts["retained_review_events"] == 2


@pytest.mark.offline
def test_erased_users_maps_the_alias_to_the_latest_time(repos):
    seed_user(repos, "a", "ana")
    entry = repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert repos.privacy.erased_users(tenant_id="a") == {"erased:ana": entry.erased_at}
    assert repos.privacy.erased_users(tenant_id="b") == {}


# ----------------------------------------------------------------------------- recipient
@pytest.mark.offline
def test_erase_recipient_deletes_the_row_and_aliases_log_and_outbox(repos):
    seed_recipient(repos, sent=2, pending=0)
    other = seed_recipient(repos, address="altro@example.org", sent=1, pending=0)
    entry = repos.privacy.erase_recipient("email", "mario@example.org", alias_for=nonce_alias, requested_by="admin",
                                          tenant_id="a")
    assert entry.alias == f"erased:{entry.ledger_id}"
    assert [r["address"] for r in _rows("SELECT address FROM alert_recipients")] == ["altro@example.org"]
    assert {r["recipient"] for r in _rows("SELECT recipient FROM alert_log")} == {entry.alias, "altro@example.org"}
    assert {r["recipient"] for r in _rows("SELECT recipient FROM alert_outbox")} == {entry.alias, "altro@example.org"}
    assert entry.counts == {"recipients": 1, "alert_log": 2, "outbox_aliased": 2, "outbox_dropped": 0}
    assert repos.alert_log.was_sent(*[getattr(other[0], f) for f in AlertKey.__dataclass_fields__], tenant_id="a")


@pytest.mark.offline
def test_erase_recipient_drops_deliveries_that_would_otherwise_still_be_sent(repos):
    seed_recipient(repos, sent=0, pending=2)
    entry = repos.privacy.erase_recipient("email", "mario@example.org", alias_for=nonce_alias, requested_by="admin",
                                          tenant_id="a")
    assert entry.counts["outbox_dropped"] == 2
    assert _rows("SELECT * FROM alert_outbox WHERE status IN ('pending', 'failed')") == []


@pytest.mark.offline
def test_erase_recipient_redacts_the_address_in_error_text(repos):
    seed_recipient(repos, sent=0, pending=0)
    key = AlertKey("dl-x", "2027-01-31", 30, "email", "mario@example.org")
    claim = repos.outbox.claim([key], stale_after_seconds=900, tenant_id="a")
    repos.outbox.finish(claim.token, DeliveryState.FAILED, error="550 rejected mario@example.org mailbox", tenant_id="a")
    entry = repos.privacy.erase_recipient("email", "mario@example.org", alias_for=nonce_alias, requested_by="admin",
                                          tenant_id="a")
    text = " ".join(str(v) for t in ("alert_log", "alert_outbox") for r in _rows(f"SELECT * FROM {t}")
                    for v in r.values())
    assert "mario@example.org" not in text and entry.alias in text


@pytest.mark.offline
def test_erase_recipient_is_blocked_while_an_alert_is_being_sent(repos):
    key = seed_recipient(repos, sent=0, pending=1)[0]
    repos.outbox.claim([key], stale_after_seconds=900, tenant_id="a")        # `sending`
    with pytest.raises(ErasureBlocked):
        repos.privacy.erase_recipient("email", "mario@example.org", alias_for=nonce_alias, requested_by="admin",
                                      tenant_id="a")
    assert _rows("SELECT * FROM alert_recipients") != [] and _rows("SELECT * FROM erasure_ledger") == []


@pytest.mark.offline
def test_erase_recipient_of_another_tenant_or_unknown_is_not_found(repos):
    seed_recipient(repos)
    for tenant, address in (("other", "mario@example.org"), ("a", "nobody@example.org")):
        with pytest.raises(NotFound):
            repos.privacy.erase_recipient("email", address, alias_for=nonce_alias, requested_by="admin",
                                          tenant_id=tenant)
    assert _rows("SELECT * FROM alert_recipients") != []


@pytest.mark.offline
def test_two_erasures_of_one_re_added_address_never_collide_on_a_unique_key(repos):
    seed_recipient(repos, sent=1, pending=0)
    first = repos.privacy.erase_recipient("email", "mario@example.org", alias_for=nonce_alias, requested_by="admin",
                                          tenant_id="a")
    seed_recipient(repos, sent=1, pending=0)                           # the same address and key again
    second = repos.privacy.erase_recipient("email", "mario@example.org", alias_for=nonce_alias, requested_by="admin",
                                           tenant_id="a")
    assert first.alias != second.alias
    assert len(_rows("SELECT * FROM alert_log")) == 2


# ----------------------------------------------------------------------------- ledger
@pytest.mark.offline
def test_the_ledger_is_append_only_and_holds_no_raw_subject(repos):
    seed_user(repos, "a", "ana@example.org")
    repos.privacy.erase_user("ana@example.org", alias_for=alias_for("erased:x"), requested_by="admin", tenant_id="a")
    text = " ".join(str(v) for r in _rows("SELECT * FROM erasure_ledger") for v in r.values())
    assert "ana@example.org" not in text and "erased:x" in text
    with connection() as conn:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM erasure_ledger")


@pytest.mark.offline
def test_list_ledger_is_tenant_scoped_and_oldest_first(repos):
    seed_user(repos, "a", "ana")
    seed_user(repos, "a", "bea")
    seed_user(repos, "b", "cleo")
    for user, tenant in (("ana", "a"), ("bea", "a"), ("cleo", "b")):
        repos.privacy.erase_user(user, alias_for=alias_for(f"erased:{user}"), requested_by="admin", tenant_id=tenant)
    assert [e.alias for e in repos.privacy.list_ledger(tenant_id="a")] == ["erased:ana", "erased:bea"]
    assert [e.alias for e in repos.privacy.list_ledger(tenant_id="b")] == ["erased:cleo"]
    assert repos.privacy.list_ledger(tenant_id="c") == []


@pytest.mark.offline
def test_the_export_lists_the_ledger_entries_a_user_requested(repos):
    seed_user(repos, "a", "admin")
    seed_user(repos, "a", "ana")
    repos.privacy.erase_user("ana", alias_for=alias_for("erased:ana"), requested_by="admin", tenant_id="a")
    assert len(repos.privacy.user_footprint("admin", tenant_id="a").sections["erasure_ledger"]) == 1


@pytest.mark.offline
@pytest.mark.parametrize("call", [
    lambda r: r.privacy.user_footprint("u", tenant_id=" "),
    lambda r: r.privacy.recipient_footprint("email", "a@b.it", tenant_id=" "),
    lambda r: r.privacy.erase_user("u", alias_for=alias_for(), requested_by="x", tenant_id=" "),
    lambda r: r.privacy.erase_recipient("email", "a@b.it", alias_for=alias_for(), requested_by="x", tenant_id=" "),
    lambda r: r.privacy.list_ledger(tenant_id=" "),
    lambda r: r.privacy.erased_users(tenant_id=" "),
    lambda r: r.privacy.user_footprint(" ", tenant_id="a"),
    lambda r: r.privacy.erase_user("u", alias_for=alias_for(), requested_by=" ", tenant_id="a"),
    lambda r: r.privacy.erase_recipient("fax", "a@b.it", alias_for=alias_for(), requested_by="x", tenant_id="a"),
])
def test_a_blank_tenant_or_subject_raises_before_anything_is_touched(repos, call):
    with pytest.raises(ValueError):
        call(repos)
