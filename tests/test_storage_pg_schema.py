"""PostgreSQL DDL, checked as text (no server needed): tenancy, audit-trail triggers, constraints, idempotency."""
import re
from contextlib import contextmanager

import pytest

from app.storage import pg_schema

TABLES = ("users", "documents", "document_pages", "extraction_results", "extraction_records", "review_events",
          "deadlines", "jobs", "company_profile",
          "conversations", "messages", "alert_recipients", "alert_log", "alert_outbox", "kpi_snapshots",
          "erasure_ledger", "model_usage", "document_chunks")
DDL = "\n".join(pg_schema.STATEMENTS)


def _table(name):
    (found,) = [s for s in pg_schema.STATEMENTS if re.match(rf"CREATE TABLE IF NOT EXISTS {name} \(", s)]
    return " ".join(found.split())


@pytest.mark.offline
def test_exactly_the_expected_tables_are_created():
    assert tuple(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", DDL)) == TABLES


@pytest.mark.offline
@pytest.mark.parametrize("name", TABLES)
def test_every_table_has_a_mandatory_tenant(name):
    assert "tenant_id TEXT NOT NULL" in _table(name)


@pytest.mark.offline
@pytest.mark.parametrize("name,reference", [
    ("documents", "FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)"),
    ("document_pages", "FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)"),
    ("extraction_results", "FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)"),
    ("extraction_records", "REFERENCES extraction_results (tenant_id, document_id, schema_name) ON DELETE CASCADE"),
    ("review_events", "FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)"),
    ("conversations", "FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)"),
    ("messages", "FOREIGN KEY (tenant_id, conversation_id) REFERENCES conversations (tenant_id, id)"),
    ("document_chunks", "FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)")])
def test_child_rows_cannot_belong_to_another_tenant(name, reference):
    assert reference in _table(name)


@pytest.mark.offline
def test_review_events_reject_update_delete_and_truncate():
    assert "RAISE EXCEPTION 'review_events is append-only'" in DDL
    assert re.search(r"BEFORE UPDATE OR DELETE ON review_events\s+FOR EACH ROW", DDL)
    assert re.search(r"BEFORE TRUNCATE ON review_events\s+FOR EACH STATEMENT", DDL)


@pytest.mark.offline
def test_erasure_ledger_rejects_update_delete_and_truncate():
    assert "RAISE EXCEPTION 'erasure_ledger is append-only'" in DDL
    assert re.search(r"BEFORE UPDATE OR DELETE ON erasure_ledger\s+FOR EACH ROW", DDL)
    assert re.search(r"BEFORE TRUNCATE ON erasure_ledger\s+FOR EACH STATEMENT", DDL)


@pytest.mark.offline
def test_erasure_ledger_is_row_protected_and_holds_no_raw_subject_column():
    assert "erasure_ledger" in pg_schema.PROTECTED_TABLES
    columns = _table("erasure_ledger")
    assert "alias TEXT NOT NULL" in columns and "subject TEXT" not in columns.replace("subject_kind TEXT", "")


@pytest.mark.offline
def test_the_vector_extension_is_created_before_the_chunk_table():
    statements = list(pg_schema.STATEMENTS)
    extension = statements.index("CREATE EXTENSION IF NOT EXISTS vector")
    assert extension < statements.index(next(s for s in statements if "document_chunks (" in s))


@pytest.mark.offline
def test_a_chunk_row_names_its_embedding_model_and_has_no_fixed_dimension():
    """A model change is a new collection (never mixed); the DDL is not tied to one model's dimension (ADR 0008)."""
    ddl = _table("document_chunks")
    assert "embedding_model TEXT NOT NULL" in ddl and "embedding vector NOT NULL" in ddl
    assert "PRIMARY KEY (document_id, embedding_model, chunk_index)" in ddl and "text_utf8 BYTEA NOT NULL" in ddl


@pytest.mark.offline
def test_the_job_status_is_checked_by_the_database():
    assert "CHECK (status IN ('queued', 'running', 'succeeded', 'failed'))" in _table("jobs")


@pytest.mark.offline
@pytest.mark.parametrize("name", ["documents", "review_events", "deadlines", "jobs", "conversations", "messages",
                                  "alert_recipients", "alert_log"])
def test_ordered_tables_have_an_insertion_sequence(name):
    assert "seq BIGINT GENERATED ALWAYS AS IDENTITY" in _table(name)


@pytest.mark.offline
def test_recipients_and_sent_alerts_are_unique_per_tenant():
    assert "UNIQUE (tenant_id, channel, address)" in _table("alert_recipients")
    assert "CHECK (channel IN ('email', 'sms'))" in _table("alert_recipients")
    assert re.search(r"CREATE UNIQUE INDEX IF NOT EXISTS ux_alert_sent_tenant ON alert_log \(tenant_id, deadline_id, "
                     r"due_date, threshold_days, channel, recipient\) WHERE status = 'sent'", DDL)


@pytest.mark.offline
def test_there_is_one_delivery_row_per_alert_and_recipient():
    ddl = _table("alert_outbox")
    assert "UNIQUE (tenant_id, deadline_id, due_date, threshold_days, channel, recipient)" in ddl
    assert "CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unknown'))" in ddl
    for column in ("deadline_id", "due_date", "channel", "recipient"):          # locked in the order Python sorts
        assert f'{column} TEXT COLLATE "C" NOT NULL' in ddl


@pytest.mark.offline
def test_every_statement_can_run_again():
    guards = ("CREATE EXTENSION IF NOT EXISTS", "CREATE TABLE IF NOT EXISTS", "CREATE INDEX IF NOT EXISTS", "CREATE UNIQUE INDEX IF NOT EXISTS",
              "CREATE OR REPLACE FUNCTION",
              "CREATE OR REPLACE TRIGGER", "DO $$\nBEGIN\n  IF NOT ")
    for statement in pg_schema.STATEMENTS:
        assert statement.lstrip().startswith(guards), statement[:60]


@pytest.mark.offline
def test_the_schema_is_created_under_an_advisory_lock_in_one_transaction():
    ran, opened = [], []

    class Restricted:
        def fetchone(self):
            return {"rolsuper": False, "rolbypassrls": False}

    class Session:
        def execute(self, query, params=()):
            ran.append(query)
            return Restricted()

    @contextmanager
    def connect():
        opened.append(1)
        yield Session()

    pg_schema.ensure_postgres_tables(connect)
    assert opened == [1] and "pg_roles" in ran[0] and "pg_advisory_xact_lock" in ran[1]
    assert ran[2:] == list(pg_schema.STATEMENTS)
