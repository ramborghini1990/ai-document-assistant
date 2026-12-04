"""SQLite upgrade of the once installation-wide tables to tenant-scoped ones (ADR 0007). Nothing is guessed: what
cannot be assigned or copied as stored stays untouched."""
import sqlite3

import pytest

from app.alerts.store import ensure_alert_tables
from app.database.database import init_db
from app.storage.factory import build_sqlite_repositories
from app.storage.schema import ensure_storage_tables

OLD_PROFILE = """
CREATE TABLE company_profile (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  company_name TEXT NOT NULL,
  vat_number TEXT,
  address TEXT,
  rsga_name TEXT,
  technical_director TEXT,
  updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
"""
OLD_CONVERSATIONS = """
CREATE TABLE conversations (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  document_id TEXT,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (user_id) REFERENCES users(id),
  FOREIGN KEY (document_id) REFERENCES documents(id)
);
"""
OLD_MESSAGES = """
CREATE TABLE messages (
  id TEXT PRIMARY KEY,
  conversation_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
  FOREIGN KEY (conversation_id) REFERENCES conversations(id)
);
"""
OLD_RECIPIENTS = """
CREATE TABLE alert_recipients (
  id TEXT PRIMARY KEY,
  channel TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
  address TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(channel, address)
);
"""
OLD_ALERT_LOG = """
CREATE TABLE alert_log (
  id TEXT PRIMARY KEY,
  deadline_id TEXT NOT NULL,
  due_date TEXT NOT NULL,
  threshold_days INTEGER NOT NULL,
  channel TEXT NOT NULL,
  recipient TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT,
  sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX ux_alert_sent
  ON alert_log(deadline_id, due_date, threshold_days, channel, recipient) WHERE status = 'sent';
"""
OLD_TABLES = {"messages": OLD_MESSAGES, "conversations": OLD_CONVERSATIONS, "company_profile": OLD_PROFILE,
              "alert_recipients": OLD_RECIPIENTS, "alert_log": OLD_ALERT_LOG}


def run(path, sql, params=()):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        found = [dict(r) for r in conn.execute(sql, params)]
        conn.commit()
        return found
    finally:
        conn.close()


def columns(path, table):
    return {r["name"] for r in run(path, f"PRAGMA table_info({table})")}


def schema_of(path):
    return run(path, "SELECT type, name, sql FROM sqlite_master ORDER BY name")


@pytest.fixture
def old_db(monkeypatch, tmp_path):
    """A database as it was before ADR 0007: the five tables without a tenant."""
    path = tmp_path / "old.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    init_db()
    ensure_alert_tables()
    conn = sqlite3.connect(path)
    for table, ddl in OLD_TABLES.items():
        conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.executescript(ddl)
    conn.commit()
    conn.close()
    return path


def old_profile(path, company="Acme Srl", vat="IT1"):
    run(path, "INSERT INTO company_profile (id, company_name, vat_number, address, rsga_name, technical_director, "
              "updated_at) VALUES (1, ?, ?, 'via Roma', '', '', '2026-11-01 08:30:00')", (company, vat))


# ----------------------------------------------------------------------------- company profile
@pytest.mark.offline
def test_the_old_profile_becomes_the_default_tenants_profile(old_db, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    old_profile(old_db)
    before = run(old_db, "SELECT * FROM company_profile")
    ensure_storage_tables()
    stored = build_sqlite_repositories().profiles.get(tenant_id="acme")
    assert (stored.company_name, stored.vat_number, stored.address, stored.updated_at) == (
        "Acme Srl", "IT1", "via Roma", "2026-11-01 08:30:00")
    assert run(old_db, "SELECT * FROM company_profile_legacy") == before


@pytest.mark.offline
@pytest.mark.parametrize("company,vat,address", [("", "", ""), ("   ", "", ""), ("EFFE.EMME S.r.l.", "IT9", "x"),
                                                 ("effe.emme", "", "")])
def test_a_blank_or_effe_emme_profile_is_not_copied(old_db, company, vat, address):
    run(old_db, "INSERT INTO company_profile (id, company_name, vat_number, address, rsga_name, technical_director) "
                "VALUES (1, ?, ?, ?, '', NULL)", (company, vat, address))
    ensure_storage_tables()
    assert run(old_db, "SELECT * FROM company_profile") == []
    assert len(run(old_db, "SELECT * FROM company_profile_legacy")) == 1


@pytest.mark.offline
def test_an_unknown_profile_layout_refuses_the_upgrade(old_db):
    run(old_db, "ALTER TABLE company_profile ADD COLUMN logo TEXT")
    old_profile(old_db)
    with pytest.raises(RuntimeError, match="company_profile.*unknown layout"):
        ensure_storage_tables()
    assert "tenant_id" not in columns(old_db, "company_profile") and not columns(old_db, "company_profile_legacy")


@pytest.mark.offline
def test_a_retired_table_is_never_overwritten(old_db):
    run(old_db, "CREATE TABLE company_profile_legacy (x TEXT)")
    old_profile(old_db)
    with pytest.raises(RuntimeError, match="already exists"):
        ensure_storage_tables()
    assert len(run(old_db, "SELECT * FROM company_profile")) == 1


@pytest.mark.offline
def test_a_profile_that_cannot_be_copied_as_stored_changes_nothing(old_db):
    run(old_db, "INSERT INTO company_profile (id, company_name, vat_number) VALUES (1, 'Acme', X'00FF')")
    with pytest.raises(RuntimeError, match="company_profile") as refused:
        ensure_storage_tables()
    assert "Acme" not in str(refused.value)
    assert "tenant_id" not in columns(old_db, "company_profile") and not columns(old_db, "company_profile_legacy")


@pytest.mark.offline
def test_the_upgrade_is_idempotent(old_db):
    old_profile(old_db)
    ensure_storage_tables()
    first = (schema_of(old_db), run(old_db, "SELECT * FROM company_profile"))
    ensure_storage_tables()
    assert (schema_of(old_db), run(old_db, "SELECT * FROM company_profile")) == first


@pytest.mark.offline
def test_a_fresh_database_gets_no_retired_table(isolated_database):
    assert "tenant_id" in columns(isolated_database, "company_profile")
    assert run(isolated_database, "SELECT name FROM sqlite_master WHERE name = 'company_profile_legacy'") == []
    assert build_sqlite_repositories().profiles.get() is None


# ----------------------------------------------------------------------------- conversations and messages
def old_conversation(path, ident="c1", user="u1"):
    run(path, "INSERT OR IGNORE INTO users (id) VALUES (?)", (user,))
    run(path, "INSERT INTO conversations (id, user_id) VALUES (?, ?)", (ident, user))


def old_message(path, ident, conversation, content, created="2026-11-01 08:30:00", role="user"):
    run(path, "INSERT INTO messages (id, conversation_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
        (ident, conversation, role, content, created))


@pytest.mark.offline
def test_old_conversations_belong_to_the_default_tenant_and_keep_their_history(old_db, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    old_conversation(old_db)
    old_message(old_db, "m2", "c1", "domanda")
    old_message(old_db, "m1", "c1", "risposta", role="assistant")       # same second: insertion order decides
    ensure_storage_tables()
    conversations = build_sqlite_repositories().conversations
    assert conversations.get("c1", tenant_id="acme").user_id == "u1"
    found = conversations.list_messages("c1", tenant_id="acme")
    assert [(m.message_id, m.content, m.created_at) for m in found] == [
        ("m2", "domanda", "2026-11-01 08:30:00"), ("m1", "risposta", "2026-11-01 08:30:00")]
    added = conversations.add_messages("c1", [("user", "ancora")], tenant_id="acme")
    assert conversations.list_messages("c1", tenant_id="acme")[-1] == added[0]


@pytest.mark.offline
def test_a_message_takes_its_conversations_tenant_and_a_tenant_is_never_overwritten(old_db):
    old_conversation(old_db)
    run(old_db, "ALTER TABLE conversations ADD COLUMN tenant_id TEXT")
    run(old_db, "UPDATE conversations SET tenant_id = 'tenant-x'")
    old_message(old_db, "m1", "c1", "domanda")
    ensure_storage_tables()
    ensure_storage_tables()
    assert run(old_db, "SELECT tenant_id FROM conversations") == [{"tenant_id": "tenant-x"}]
    assert run(old_db, "SELECT tenant_id FROM messages") == [{"tenant_id": "tenant-x"}]


@pytest.mark.offline
def test_an_orphan_message_is_never_assigned(old_db):
    old_message(old_db, "m1", "sparita", "domanda")
    ensure_storage_tables()
    assert run(old_db, "SELECT tenant_id, content FROM messages") == [{"tenant_id": None, "content": "domanda"}]
    assert build_sqlite_repositories().conversations.list_messages("sparita") == []


@pytest.mark.offline
def test_a_conversations_table_without_the_document_column_gets_it(old_db):
    run(old_db, "DROP TABLE conversations")
    run(old_db, "CREATE TABLE conversations (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, "
                "created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
    old_conversation(old_db)
    ensure_storage_tables()
    assert build_sqlite_repositories().conversations.get("c1").document_id is None


# ----------------------------------------------------------------------------- recipients and alert log
def old_recipient(path, ident, address, channel="email", active=1):
    run(path, "INSERT INTO alert_recipients (id, channel, address, active) VALUES (?, ?, ?, ?)",
        (ident, channel, address, active))


def old_log(path, ident, deadline, status="sent"):
    run(path, "INSERT INTO alert_log (id, deadline_id, due_date, threshold_days, channel, recipient, status, sent_at) "
              "VALUES (?, ?, '2027-01-31', 7, 'email', 'a@b.it', ?, '2026-11-01 08:30:00')", (ident, deadline, status))


def old_deadline(path, ident, tenant):
    if "tenant_id" not in columns(path, "deadlines"):
        run(path, "ALTER TABLE deadlines ADD COLUMN tenant_id TEXT")
    run(path, "INSERT INTO deadlines (id, module_id, schema_name, field_name, description, due_date, thresholds, "
              "tenant_id) VALUES (?, 'm', 's', 'f', 'd', '2027-01-31', '[7]', ?)", (ident, tenant))


@pytest.mark.offline
def test_old_recipients_belong_to_the_default_tenant_and_keep_id_order_and_state(old_db, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    old_recipient(old_db, "r2", "z@b.it")
    old_recipient(old_db, "r1", "+393331234567", channel="sms")
    old_recipient(old_db, "r0", "spento@b.it", active=0)
    before = run(old_db, "SELECT * FROM alert_recipients")
    ensure_storage_tables()
    recipients = build_sqlite_repositories().recipients
    assert [(r.recipient_id, r.address) for r in recipients.list_active(tenant_id="acme")] == [
        ("r2", "z@b.it"), ("r1", "+393331234567")]
    assert recipients.add("email", "spento@b.it", tenant_id="acme").recipient_id == "r0"
    assert run(old_db, "SELECT * FROM alert_recipients_legacy") == before
    assert recipients.list_active(tenant_id="altro") == []


@pytest.mark.offline
def test_an_old_log_entry_follows_its_deadlines_tenant_and_sent_stays_sent(old_db, monkeypatch):
    monkeypatch.setenv("DEFAULT_TENANT_ID", "acme")
    old_deadline(old_db, "dl-b", "tenant-b")
    old_deadline(old_db, "dl-old", None)                                  # stamped by the same run, before the log
    for ident, deadline in (("l1", "dl-b"), ("l2", "dl-old"), ("l3", "dl-sparita")):
        old_log(old_db, ident, deadline)
    ensure_storage_tables()
    assert {r["id"]: r["tenant_id"] for r in run(old_db, "SELECT id, tenant_id FROM alert_log")} == {
        "l1": "tenant-b", "l2": "acme", "l3": "acme"}
    log = build_sqlite_repositories().alert_log
    assert log.was_sent("dl-b", "2027-01-31", 7, "email", "a@b.it", tenant_id="tenant-b")
    assert not log.was_sent("dl-b", "2027-01-31", 7, "email", "a@b.it", tenant_id="acme")


@pytest.mark.offline
def test_the_old_sent_index_is_replaced_by_a_per_tenant_one(old_db):
    ensure_storage_tables()
    names = {r["name"] for r in run(old_db, "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "ux_alert_sent_tenant" in names and "ux_alert_sent" not in names


@pytest.mark.offline
def test_an_unknown_recipient_layout_refuses_the_upgrade(old_db):
    run(old_db, "ALTER TABLE alert_recipients ADD COLUMN note TEXT")
    old_recipient(old_db, "r1", "a@b.it")
    with pytest.raises(RuntimeError, match="alert_recipients.*unknown layout"):
        ensure_storage_tables()
    assert "tenant_id" not in columns(old_db, "alert_recipients")


@pytest.mark.offline
@pytest.mark.parametrize("column,value", [("address", "X'00FF'"), ("active", "7"), ("id", "NULL")])
def test_a_recipient_that_cannot_be_copied_as_stored_changes_nothing(old_db, column, value):
    old_recipient(old_db, "r1", "riservato@b.it")
    run(old_db, f"UPDATE alert_recipients SET {column} = {value}")
    with pytest.raises(RuntimeError, match="alert_recipients") as refused:
        ensure_storage_tables()
    assert "riservato" not in str(refused.value)
    assert "tenant_id" not in columns(old_db, "alert_recipients")
    assert not columns(old_db, "alert_recipients_legacy")


@pytest.mark.offline
def test_the_alert_upgrade_is_idempotent(old_db):
    old_recipient(old_db, "r1", "a@b.it")
    old_log(old_db, "l1", "dl-x")
    ensure_storage_tables()

    def state():
        return schema_of(old_db), run(old_db, "SELECT * FROM alert_recipients"), run(old_db, "SELECT * FROM alert_log")

    first = state()
    ensure_storage_tables()
    assert state() == first
