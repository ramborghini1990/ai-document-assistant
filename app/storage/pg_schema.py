"""PostgreSQL DDL (ADR 0004). `ensure_postgres_tables()` is idempotent and runs as one transaction under an advisory
lock, so processes that start together cannot race. PostgreSQL 14 or newer (`CREATE OR REPLACE TRIGGER`) with the
`pgvector` extension available (ADR 0008): the connecting role must be allowed to create it, or an administrator must
have created it already. A server without it fails the whole setup.

Differences from the SQLite schema, all on purpose:
- `tenant_id` is mandatory everywhere, and child rows reference `(tenant_id, id)`, so the database itself rejects a
  child that belongs to another tenant than its parent. Ids stay globally unique, as in SQLite.
- `users` is created here (per tenant). Columns that are ordered or compared are `COLLATE "C"`, as SQLite compares them.
- `seq` replaces SQLite's `rowid` for insertion order.
- Page text, chunk text and message content are `BYTEA` (UTF-8): `TEXT` cannot hold the NUL character that some PDFs
  produce.
- `document_chunks` (the vector index, ADR 0008) has no SQLite counterpart: SQLite installs keep vectors in Chroma. Its
  `embedding` column has no fixed dimension; rows are separated by `embedding_model`.
Timestamps and JSON stay `TEXT`, so values are stored exactly as given.

Row-level security (ADR 0010): every table has it enabled and forced, with the policy `tenant_isolation`: a transaction
reads and writes the rows of the tenant it was bound to (`pg_connection.tenant_session`), and none without one. The
single exception is `cross_tenant_count`: reading active deadlines while the count flag is set (a count, and the
scheduler's tenant list, ADR 0012). Policies do not apply to
a superuser or a `BYPASSRLS` role, so the setup refuses to run as one. The blocks below change only what is missing,
because `ALTER TABLE` and `CREATE POLICY` lock exclusively: a changed policy needs a new name and a statement that drops
the old one.
"""
from __future__ import annotations

from typing import Tuple

from app.storage.errors import StorageError
from app.storage.pg_connection import COUNT_SETTING, TENANT_SETTING, Connect, PgSession, connection

_LOCK_KEY = 4_071_202_612
_NOW = """to_char(clock_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')"""

#: The rows of the session tenant. After a transaction-local setting ends, a reused session reports `''`, not NULL.
OWN_ROWS = f"tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')"

_ENABLE = """DO $$
BEGIN
  IF NOT (SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE oid = '{table}'::regclass) THEN
    ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
    ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
  END IF;
END
$$"""
_POLICY = """DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_policy WHERE polrelid = '{table}'::regclass AND polname = '{name}') THEN
    CREATE POLICY {name} ON {table} {rule};
  END IF;
END
$$"""
_COUNT_RULE = "FOR SELECT USING (active AND current_setting('{setting}', true) = 'on')"
#: Every table of this module.
_PROTECTED: Tuple[str, ...] = (
    "users", "documents", "document_pages", "extraction_results", "extraction_records", "review_events", "deadlines",
    "jobs", "company_profile", "conversations", "messages", "alert_recipients", "alert_log", "alert_outbox",
    "kpi_snapshots", "document_chunks", "erasure_ledger", "model_usage")


#: The same tables and policy names, for a check that does not create anything (`pg_backup.verify_row_security`).
PROTECTED_TABLES: Tuple[str, ...] = _PROTECTED
TENANT_POLICY = "tenant_isolation"
COUNT_POLICY = "cross_tenant_count"


def _row_security() -> Tuple[str, ...]:
    own = f"FOR ALL USING ({OWN_ROWS}) WITH CHECK ({OWN_ROWS})"
    out = []
    for table in _PROTECTED:
        out.append(_ENABLE.format(table=table))
        out.append(_POLICY.format(table=table, name=TENANT_POLICY, rule=own))
    # permissive policies add up: this one widens reading only, so a write still needs `tenant_isolation`
    out.append(_POLICY.format(table="deadlines", name=COUNT_POLICY,
                              rule=_COUNT_RULE.format(setting=COUNT_SETTING)))
    return tuple(out)


_TABLE_STATEMENTS: Tuple[str, ...] = (
    f"""CREATE TABLE IF NOT EXISTS users (
  tenant_id TEXT NOT NULL,
  id TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT {_NOW},
  PRIMARY KEY (tenant_id, id)
)""",
    """CREATE TABLE IF NOT EXISTS documents (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  filename TEXT NOT NULL,
  uploaded_at TEXT COLLATE "C" NOT NULL,
  removed_at TEXT,
  seq BIGINT GENERATED ALWAYS AS IDENTITY,
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)
)""",
    """CREATE TABLE IF NOT EXISTS document_pages (
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  page_index INTEGER NOT NULL,
  page_number BIGINT NOT NULL,
  text_utf8 BYTEA NOT NULL,
  extra_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (document_id, page_index),
  UNIQUE (document_id, page_number),
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
)""",
    """CREATE TABLE IF NOT EXISTS extraction_results (
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  schema_name TEXT COLLATE "C" NOT NULL,
  module_id TEXT,
  errors_json TEXT,
  processed_json TEXT,
  saved_at TEXT NOT NULL,
  PRIMARY KEY (document_id, schema_name),
  UNIQUE (tenant_id, document_id, schema_name),
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
)""",
    """CREATE TABLE IF NOT EXISTS extraction_records (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  schema_name TEXT COLLATE "C" NOT NULL,
  position INTEGER NOT NULL,
  record_key TEXT,
  source_page BIGINT,
  record_json TEXT NOT NULL,
  FOREIGN KEY (tenant_id, document_id, schema_name)
    REFERENCES extraction_results (tenant_id, document_id, schema_name) ON DELETE CASCADE
)""",
    """CREATE TABLE IF NOT EXISTS review_events (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  module_id TEXT,
  schema_name TEXT NOT NULL,
  record_key TEXT,
  source_page BIGINT,
  field_name TEXT NOT NULL,
  old_json TEXT,
  new_json TEXT NOT NULL,
  reviewer_id TEXT NOT NULL,
  reviewed_at TEXT COLLATE "C" NOT NULL,
  reason TEXT,
  seq BIGINT GENERATED ALWAYS AS IDENTITY,
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
)""",
    f"""CREATE TABLE IF NOT EXISTS deadlines (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  module_id TEXT NOT NULL,
  schema_name TEXT NOT NULL,
  field_name TEXT NOT NULL,
  description TEXT NOT NULL,
  due_date TEXT COLLATE "C" NOT NULL,
  thresholds TEXT NOT NULL,
  source_document TEXT,
  source_page BIGINT,
  source_document_id TEXT,
  active BOOLEAN NOT NULL DEFAULT TRUE,
  created_at TEXT NOT NULL DEFAULT {_NOW},
  seq BIGINT GENERATED ALWAYS AS IDENTITY
)""",
    """CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
  requested_by TEXT NOT NULL,
  params_json TEXT NOT NULL,
  progress_done BIGINT NOT NULL DEFAULT 0,
  progress_total BIGINT NOT NULL DEFAULT 0,
  result_json TEXT,
  error_code TEXT,
  error_message TEXT,
  created_at TEXT COLLATE "C" NOT NULL,
  started_at TEXT COLLATE "C",
  heartbeat_at TEXT COLLATE "C",
  finished_at TEXT,
  seq BIGINT GENERATED ALWAYS AS IDENTITY
)""",
    """CREATE TABLE IF NOT EXISTS company_profile (
  tenant_id TEXT NOT NULL PRIMARY KEY,
  company_name TEXT NOT NULL,
  vat_number TEXT,
  address TEXT,
  rsga_name TEXT,
  technical_director TEXT,
  updated_at TEXT
)""",
    """CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  document_id TEXT,
  created_at TEXT,
  seq BIGINT GENERATED ALWAYS AS IDENTITY,
  UNIQUE (tenant_id, id),
  FOREIGN KEY (tenant_id, user_id) REFERENCES users (tenant_id, id)
)""",
    """CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL,
  role TEXT NOT NULL,
  content_utf8 BYTEA NOT NULL,
  created_at TEXT,
  seq BIGINT GENERATED ALWAYS AS IDENTITY,
  FOREIGN KEY (tenant_id, conversation_id) REFERENCES conversations (tenant_id, id)
)""",
    """CREATE TABLE IF NOT EXISTS alert_recipients (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  channel TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
  address TEXT NOT NULL,
  active BOOLEAN NOT NULL DEFAULT TRUE,
  seq BIGINT GENERATED ALWAYS AS IDENTITY,
  UNIQUE (tenant_id, channel, address)
)""",
    """CREATE TABLE IF NOT EXISTS alert_log (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  deadline_id TEXT NOT NULL,
  due_date TEXT NOT NULL,
  threshold_days BIGINT NOT NULL,
  channel TEXT NOT NULL,
  recipient TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT,
  sent_at TEXT,
  seq BIGINT GENERATED ALWAYS AS IDENTITY
)""",
    """CREATE TABLE IF NOT EXISTS alert_outbox (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  deadline_id TEXT COLLATE "C" NOT NULL,
  due_date TEXT COLLATE "C" NOT NULL,
  threshold_days BIGINT NOT NULL,
  channel TEXT COLLATE "C" NOT NULL,
  recipient TEXT COLLATE "C" NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unknown')),
  claim_token TEXT,
  claimed_at TEXT COLLATE "C",
  attempts BIGINT NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (tenant_id, deadline_id, due_date, threshold_days, channel, recipient)
)""",
    """CREATE TABLE IF NOT EXISTS kpi_snapshots (
  tenant_id TEXT NOT NULL,
  month TEXT NOT NULL,
  taken_on TEXT COLLATE "C" NOT NULL,
  active_count BIGINT NOT NULL,
  overdue_count BIGINT NOT NULL,
  due_soon_count BIGINT NOT NULL,
  PRIMARY KEY (tenant_id, month)
)""",
    """CREATE TABLE IF NOT EXISTS erasure_ledger (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  subject_kind TEXT NOT NULL CHECK (subject_kind IN ('user', 'recipient')),
  alias TEXT NOT NULL,
  requested_by TEXT NOT NULL,
  erased_at TEXT COLLATE "C" NOT NULL,
  counts_json TEXT NOT NULL,
  seq BIGINT GENERATED ALWAYS AS IDENTITY
)""",
    """CREATE TABLE IF NOT EXISTS model_usage (
  tenant_id TEXT NOT NULL,
  period TEXT NOT NULL,
  kind TEXT NOT NULL,
  used BIGINT NOT NULL CHECK (used >= 0),
  PRIMARY KEY (tenant_id, period, kind)
)""",
    "CREATE EXTENSION IF NOT EXISTS vector",
    """CREATE TABLE IF NOT EXISTS document_chunks (
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  embedding_model TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  page_number BIGINT NOT NULL,
  text_utf8 BYTEA NOT NULL,
  embedding vector NOT NULL,
  PRIMARY KEY (document_id, embedding_model, chunk_index),
  FOREIGN KEY (tenant_id, document_id) REFERENCES documents (tenant_id, id)
)""",
    """CREATE OR REPLACE FUNCTION review_events_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'review_events is append-only'; END
$$""",
    """CREATE OR REPLACE TRIGGER review_events_no_change BEFORE UPDATE OR DELETE ON review_events
FOR EACH ROW EXECUTE FUNCTION review_events_append_only()""",
    """CREATE OR REPLACE TRIGGER review_events_no_truncate BEFORE TRUNCATE ON review_events
FOR EACH STATEMENT EXECUTE FUNCTION review_events_append_only()""",
    """CREATE OR REPLACE FUNCTION erasure_ledger_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN RAISE EXCEPTION 'erasure_ledger is append-only'; END
$$""",
    """CREATE OR REPLACE TRIGGER erasure_ledger_no_change BEFORE UPDATE OR DELETE ON erasure_ledger
FOR EACH ROW EXECUTE FUNCTION erasure_ledger_append_only()""",
    """CREATE OR REPLACE TRIGGER erasure_ledger_no_truncate BEFORE TRUNCATE ON erasure_ledger
FOR EACH STATEMENT EXECUTE FUNCTION erasure_ledger_append_only()""",
    "CREATE INDEX IF NOT EXISTS ix_documents_tenant ON documents (tenant_id, uploaded_at)",
    "CREATE INDEX IF NOT EXISTS ix_review_events_reviewer ON review_events (tenant_id, reviewer_id)",
    "CREATE INDEX IF NOT EXISTS ix_erasure_ledger_tenant ON erasure_ledger (tenant_id, erased_at)",
    "CREATE INDEX IF NOT EXISTS ix_extraction_records_doc ON extraction_records (document_id, schema_name, position)",
    "CREATE INDEX IF NOT EXISTS ix_review_events_doc ON review_events (tenant_id, document_id, reviewed_at)",
    "CREATE INDEX IF NOT EXISTS ix_deadlines_tenant ON deadlines (tenant_id, due_date) WHERE active",
    "CREATE INDEX IF NOT EXISTS ix_deadlines_source_document ON deadlines (tenant_id, source_document_id)",
    "CREATE INDEX IF NOT EXISTS ix_jobs_tenant_created ON jobs (tenant_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_messages_conversation ON messages (tenant_id, conversation_id, seq)",
    "CREATE INDEX IF NOT EXISTS ix_document_chunks_scope ON document_chunks (tenant_id, document_id, embedding_model)",
    "CREATE INDEX IF NOT EXISTS ix_alert_outbox_claim ON alert_outbox (tenant_id, claim_token)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_alert_sent_tenant ON alert_log "
    "(tenant_id, deadline_id, due_date, threshold_days, channel, recipient) WHERE status = 'sent'",
)

STATEMENTS: Tuple[str, ...] = _TABLE_STATEMENTS + _row_security()


def _require_restricted_role(db: PgSession) -> None:
    """Fail closed: a role that may skip the policies, or whose attributes cannot be read, never serves the data."""
    role = db.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user").fetchone()
    if role is None or role["rolsuper"] is not False or role["rolbypassrls"] is not False:
        raise StorageError("the PostgreSQL role of DATABASE_URL must be neither a superuser nor BYPASSRLS: row-level "
                           "security would not apply to it (README.md, 'Optional: PostgreSQL backend'; ADR 0010)")


def ensure_postgres_tables(connect: Connect = connection) -> None:
    """Idempotent. `StorageError`, before any DDL, for a role that row-level security would not bind."""
    with connect() as db:
        _require_restricted_role(db)
        db.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))
        for statement in STATEMENTS:
            db.execute(statement)
