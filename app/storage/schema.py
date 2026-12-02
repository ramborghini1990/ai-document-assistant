"""Storage DDL and the additive tenant migration (ADR-012).

`ensure_storage_tables()` is idempotent but not atomic: `executescript()` commits the pending `ALTER TABLE`
statements before it runs the DDL, so a failure in the DDL leaves the migration half applied. Every step is
guarded (`IF NOT EXISTS`, column check, `tenant_id IS NULL`), so running it again is always safe and completes it.
It needs the base tables created by `init_db()` and
`ensure_alert_tables()` and raises (naming the table) when they are missing, so it never creates a second,
diverging copy of a legacy table.

What it does:
- creates the new tables (`document_pages`, `extraction_results`, `extraction_records`, `review_events`, `jobs`),
  each with `tenant_id NOT NULL`;
- adds a nullable `tenant_id` (and `documents.removed_at`) to the legacy `documents` and `deadlines` tables;
- stamps rows that have no tenant yet with the configured default tenant. Rows written later by the legacy
  writers (`create_document`, `upsert_deadline`) stay NULL, hence invisible to the repositories, until the
  next run. Existing tenants are never overwritten;
- makes `review_events` append-only with triggers (ISO 14001 audit trail).

Other legacy tables (`users`, `conversations`, `messages`, `alert_log`, `alert_recipients`,
`company_profile`) get no tenant column yet: see ADR 0001, "Storage layer".
"""
from __future__ import annotations

import sqlite3
from typing import Tuple

from app.config import get_default_tenant_id
from app.storage.connection import connection

NEW_TABLES: Tuple[str, ...] = ("document_pages", "extraction_results", "extraction_records", "review_events", "jobs")
_REQUIRED_BASE_TABLES: Tuple[str, ...] = ("documents", "deadlines")

_DDL = """
CREATE TABLE IF NOT EXISTS document_pages (
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL REFERENCES documents(id),
  page_index INTEGER NOT NULL,
  page_number INTEGER NOT NULL,
  text TEXT NOT NULL,
  extra_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (document_id, page_index),
  UNIQUE (document_id, page_number)
);

CREATE TABLE IF NOT EXISTS extraction_results (
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL REFERENCES documents(id),
  schema_name TEXT NOT NULL,
  module_id TEXT,
  errors_json TEXT,
  processed_json TEXT,
  saved_at TEXT NOT NULL,
  PRIMARY KEY (document_id, schema_name)
);

CREATE TABLE IF NOT EXISTS extraction_records (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL,
  schema_name TEXT NOT NULL,
  position INTEGER NOT NULL,
  record_key TEXT,
  source_page INTEGER,
  record_json TEXT NOT NULL,
  FOREIGN KEY (document_id, schema_name)
    REFERENCES extraction_results(document_id, schema_name) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS review_events (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL REFERENCES documents(id),
  module_id TEXT,
  schema_name TEXT NOT NULL,
  record_key TEXT,
  source_page INTEGER,
  field_name TEXT NOT NULL,
  old_json TEXT,
  new_json TEXT NOT NULL,
  reviewer_id TEXT NOT NULL,
  reviewed_at TEXT NOT NULL,
  reason TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed')),
  requested_by TEXT NOT NULL,
  params_json TEXT NOT NULL,
  progress_done INTEGER NOT NULL DEFAULT 0,
  progress_total INTEGER NOT NULL DEFAULT 0,
  result_json TEXT,
  error_code TEXT,
  error_message TEXT,
  created_at TEXT NOT NULL,
  started_at TEXT,
  heartbeat_at TEXT,
  finished_at TEXT
);

CREATE TRIGGER IF NOT EXISTS review_events_no_update BEFORE UPDATE ON review_events
BEGIN SELECT RAISE(ABORT, 'review_events is append-only'); END;

CREATE TRIGGER IF NOT EXISTS review_events_no_delete BEFORE DELETE ON review_events
BEGIN SELECT RAISE(ABORT, 'review_events is append-only'); END;

CREATE INDEX IF NOT EXISTS ix_extraction_records_doc ON extraction_records(document_id, schema_name, position);
CREATE INDEX IF NOT EXISTS ix_review_events_doc ON review_events(tenant_id, document_id, reviewed_at);
CREATE INDEX IF NOT EXISTS ix_jobs_tenant_created ON jobs(tenant_id, created_at);
"""


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    if column not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def ensure_storage_tables() -> None:
    tenant = get_default_tenant_id()
    with connection() as conn:
        existing = {str(r["name"]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in _REQUIRED_BASE_TABLES:
            if table not in existing:
                raise RuntimeError(
                    f"ensure_storage_tables: base table '{table}' is missing; run init_db() and "
                    "ensure_alert_tables() first"
                )
        _add_column(conn, "documents", "tenant_id", "TEXT")
        _add_column(conn, "documents", "removed_at", "TEXT")
        _add_column(conn, "deadlines", "tenant_id", "TEXT")
        conn.executescript(_DDL)
        conn.execute("CREATE INDEX IF NOT EXISTS ix_documents_tenant ON documents(tenant_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_deadlines_tenant ON deadlines(tenant_id)")
        conn.execute("UPDATE documents SET tenant_id = ? WHERE tenant_id IS NULL", (tenant,))
        conn.execute("UPDATE deadlines SET tenant_id = ? WHERE tenant_id IS NULL", (tenant,))
