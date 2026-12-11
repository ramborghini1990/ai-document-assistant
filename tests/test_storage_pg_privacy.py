"""PostgreSQL `PrivacyRepository`, offline (ADR 0020): statement shape on a recording session. Server behaviour (the
triggers, the policies, concurrency) is proved by `tests/storage_contract` with `TEST_DATABASE_URL`."""
import re
from contextlib import contextmanager
from pathlib import Path

import pytest

from app.storage import pg_locks
from app.storage.errors import ErasureBlocked, NotFound
from app.storage.factory import build_postgres_repositories

ROOT = Path(__file__).resolve().parent.parent
BIND = "SELECT set_config(%s, %s, true)"
WRITE = re.compile(r"\b(INSERT INTO|UPDATE|DELETE FROM)\s+(\w+)")


class Cursor:
    def __init__(self, rows=(), count=0):
        self._rows, self.rowcount = list(rows), count

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class Session:
    """Records every statement (the tenant binding apart) and answers by a fragment of its text."""

    def __init__(self, **answers):
        self.statements, self.settings, self._answers = [], [], answers

    def execute(self, query, params=()):
        if query == BIND:
            self.settings.append(tuple(params))
            return Cursor()
        text = " ".join(query.split())
        self.statements.append((text, tuple(params)))
        for fragment, rows in self._answers.items():
            if fragment in text:
                return Cursor(rows)
        return Cursor()

    def executemany(self, query, rows):
        self.statements.append((query, tuple(rows)))


def _repos(session):
    @contextmanager
    def connect():
        yield session

    return build_postgres_repositories(connect=connect)


DOCUMENTS = "FROM documents WHERE tenant_id = %s AND user_id = %s ORDER BY seq"
ACTIVE_JOBS = "FROM jobs WHERE tenant_id = %s AND requested_by = %s AND status = ANY"
ONE_DOCUMENT = [{"id": "d", "filename": "f.pdf", "uploaded_at": "x", "removed_at": None}]


def _erase_user(session):
    return _repos(session).privacy.erase_user("u", alias_for=lambda i: "erased:x", requested_by="admin",
                                              tenant_id="t")


@pytest.mark.offline
def test_erase_user_locks_the_documents_before_anything_else():
    session = Session()
    with pytest.raises(NotFound):
        _erase_user(session)
    first = session.statements[0][0]
    assert first.startswith("SELECT id FROM documents") and first.endswith("ORDER BY id FOR UPDATE")
    assert session.settings == [("app.tenant_id", "t")]


USER_LOCK = "SELECT 1 AS found FROM users WHERE tenant_id = %s AND id = %s FOR UPDATE"


@pytest.mark.offline
def test_erase_user_takes_the_user_locks_after_the_documents_and_before_reading_anything():
    session = Session()
    with pytest.raises(NotFound):
        _erase_user(session)
    texts = [s for s, _ in session.statements]
    assert texts[0].startswith("SELECT id FROM documents") and texts[0].endswith("FOR UPDATE")
    assert texts[1].startswith("SELECT pg_advisory_xact_lock(") and "shared" not in texts[1]       # exclusive
    assert (texts[2], session.statements[2][1]) == (USER_LOCK, ("t", "u"))
    assert texts[3].startswith("SELECT id, created_at FROM users")                                 # only then the reads


@pytest.mark.offline
def test_the_user_lock_key_is_one_value_per_tenant_and_user():
    keys = {pg_locks.user_key(t, u) for t, u in (("t", "u"), ("u", "t"), ("t", "u2"), ("t2", "u"), ("tu", ""), ("", "tu"))}
    assert len(keys) == 6                                           # no two subjects share a key by concatenation
    assert pg_locks.user_key("t", "u") == pg_locks.user_key("t", "u")


@pytest.mark.offline
def test_job_creation_takes_the_shared_side_of_the_same_lock_before_its_insert():
    erase, create = Session(), Session()
    with pytest.raises(NotFound):
        _erase_user(erase)
    _repos(create).jobs.create("kind", "u", {}, tenant_id="t")
    (lock, lock_params), (insert, _) = create.statements[0], create.statements[1]
    assert lock.startswith("SELECT pg_advisory_xact_lock_shared(") and insert.startswith("INSERT INTO jobs")
    assert lock_params == erase.statements[1][1]                    # the same key: the shared side waits for the exclusive


@pytest.mark.offline
@pytest.mark.parametrize("call", [lambda r: r.documents.add("u", "f.pdf", tenant_id="t"),
                                  lambda r: r.conversations.create("u", tenant_id="t")])
def test_a_writer_that_needs_the_user_row_holds_a_key_share_lock_on_it(call):
    session = Session()
    with pytest.raises(NotFound):
        call(_repos(session))
    assert session.statements[0][0] == ("SELECT 1 AS found FROM users WHERE tenant_id = %s AND id = %s "
                                        "FOR KEY SHARE")


@pytest.mark.offline
def test_the_not_found_message_of_an_erasure_is_fixed_and_names_no_subject():
    with pytest.raises(NotFound) as caught:
        _repos(Session()).privacy.erase_user("ana.rossi@azienda.example", alias_for=lambda i: "x", requested_by="admin",
                                             tenant_id="tenant-alfa")
    assert str(caught.value) == "user not found"


@pytest.mark.offline
def test_nothing_is_written_when_the_subject_is_unknown():
    session = Session()
    with pytest.raises(NotFound):
        _erase_user(session)
    assert not [s for s, _ in session.statements if WRITE.match(s)]


@pytest.mark.offline
def test_nothing_is_written_when_a_job_is_active():
    session = Session(**{DOCUMENTS: ONE_DOCUMENT, ACTIVE_JOBS: [{"n": 1}]})
    with pytest.raises(ErasureBlocked):
        _erase_user(session)
    assert not [s for s, _ in session.statements if WRITE.match(s)]


@pytest.mark.offline
def test_the_erasure_runs_its_writes_in_the_documented_order_and_ends_with_the_ledger():
    session = Session(**{DOCUMENTS: ONE_DOCUMENT, ACTIVE_JOBS: [{"n": 0}]})
    with pytest.raises(Exception):                       # the double has no ledger row to return: the writes are seen
        _erase_user(session)
    writes = [WRITE.match(s).group(2) for s, _ in session.statements if WRITE.match(s)]
    assert writes == ["users", "messages", "conversations", "documents", "jobs", "users", "erasure_ledger"]


@pytest.mark.offline
def test_an_erasure_never_writes_the_audit_trail_or_the_ledger_except_by_insert():
    """Whatever the call, no statement of this module updates or deletes `review_events` or `erasure_ledger`."""
    for name in ("pg_privacy.py", "sqlite_privacy.py"):
        source = (ROOT / "app" / "storage" / name).read_text(encoding="utf-8")
        for verb, table in WRITE.findall(source):
            if table in ("review_events", "erasure_ledger"):
                assert (verb, table) == ("INSERT INTO", "erasure_ledger"), f"{name}: {verb} {table}"


@pytest.mark.offline
def test_the_recipient_erasure_statements_filter_on_the_tenant_and_channel():
    session = Session()
    with pytest.raises(NotFound):
        _repos(session).privacy.erase_recipient("email", "a@b.it", alias_for=lambda i: "x", requested_by="admin",
                                                tenant_id="t")
    assert all(params[:3] == ("t", "email", "a@b.it") for _, params in session.statements)
