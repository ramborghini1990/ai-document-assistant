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
- makes `review_events` append-only with triggers (ISO 14001 audit trail);
- upgrades the pre-repository `document_pages` table (`document_id, page_number, text, is_scanned`): it is renamed
  to `document_pages_legacy` and its pages are copied into the current table, in one transaction of their own. A
  page takes the tenant of its document, `page_index` follows `page_number`, and `is_scanned` moves into
  `extra_json`. Pages of removed documents are not copied and are deleted from the legacy table. Anything else
  that cannot be copied as stored (see `_copy_legacy_pages`) refuses the whole upgrade.

- creates `company_profile` (one row per tenant); a table of the old single-row layout is rebuilt
  (`schema_upgrades.py`, ADR 0007);
- creates `conversations` and `messages`, and adds a nullable `tenant_id` to older ones: an old conversation goes to the
  default tenant, a message to its conversation's tenant, and a message without a conversation stays unassigned;
- creates `alert_recipients` (unique per tenant; an older table is rebuilt and its rows go to the default tenant) and
  `alert_log`; an older log gets a nullable `tenant_id`, each row taking its deadline's tenant (the default tenant when
  the deadline is gone), and `sent` becomes unique per tenant;
- creates `alert_outbox`, one delivery row per alert and recipient (ADR 0012);
- creates `kpi_snapshots`, one row of deadline figures per tenant and month (ADR 0014);
- creates `model_usage`, one counter of model operations per tenant, month and kind (ADR 0021);
- creates `erasure_ledger`, the append-only receipt of every personal data erasure (aliases and counts, never the
  erased value, ADR 0020), and an index on `review_events(tenant_id, reviewer_id)` for the subject export.

The legacy `users` table gets no tenant column (ADR 0007).
"""
from __future__ import annotations

import itertools
import logging
import sqlite3
from typing import Any, Dict, List, Tuple

from app.config import get_default_tenant_id
from app.storage import prepare
from app.storage.connection import connection
from app.storage.schema_upgrades import (add_column, scope_alert_log, scope_conversations, table_columns,
                                         upgrade_company_profile, upgrade_recipients)

logger = logging.getLogger(__name__)

NEW_TABLES: Tuple[str, ...] = ("document_pages", "extraction_results", "extraction_records", "review_events", "jobs")
LEGACY_PAGES_TABLE = "document_pages_legacy"
_REQUIRED_BASE_TABLES: Tuple[str, ...] = ("documents", "deadlines")
_LEGACY_PAGE_COLUMNS = frozenset({"document_id", "page_number", "text", "is_scanned"})
_ADDED_PAGE_COLUMNS = frozenset({"tenant_id", "page_index", "extra_json"})
_REFUSED = "ensure_storage_tables: the legacy document_pages table was not upgraded and its pages are unchanged"

_PAGES_DDL = """
CREATE TABLE IF NOT EXISTS document_pages (
  tenant_id TEXT NOT NULL,
  document_id TEXT NOT NULL REFERENCES documents(id),
  page_index INTEGER NOT NULL,
  page_number INTEGER NOT NULL,
  text TEXT NOT NULL,
  extra_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (document_id, page_index),
  UNIQUE (document_id, page_number)
)
"""

_PROFILE_DDL = """
CREATE TABLE IF NOT EXISTS company_profile (
  tenant_id TEXT NOT NULL PRIMARY KEY,
  company_name TEXT NOT NULL,
  vat_number TEXT,
  address TEXT,
  rsga_name TEXT,
  technical_director TEXT,
  updated_at TEXT
)
"""

_CONVERSATIONS_DDL = """
CREATE TABLE IF NOT EXISTS conversations (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  user_id TEXT NOT NULL REFERENCES users(id),
  document_id TEXT REFERENCES documents(id),
  created_at TEXT
);

CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  conversation_id TEXT NOT NULL REFERENCES conversations(id),
  role TEXT NOT NULL,
  content TEXT NOT NULL,
  created_at TEXT
)
"""

_RECIPIENTS_DDL = """
CREATE TABLE IF NOT EXISTS alert_recipients (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  channel TEXT NOT NULL CHECK (channel IN ('email', 'sms')),
  address TEXT NOT NULL,
  active INTEGER NOT NULL DEFAULT 1,
  UNIQUE (tenant_id, channel, address)
)
"""

_ALERT_LOG_DDL = """
CREATE TABLE IF NOT EXISTS alert_log (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  deadline_id TEXT NOT NULL,
  due_date TEXT NOT NULL,
  threshold_days INTEGER NOT NULL,
  channel TEXT NOT NULL,
  recipient TEXT NOT NULL,
  status TEXT NOT NULL,
  error TEXT,
  sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
)
"""

_OUTBOX_DDL = """
CREATE TABLE IF NOT EXISTS alert_outbox (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  deadline_id TEXT NOT NULL,
  due_date TEXT NOT NULL,
  threshold_days INTEGER NOT NULL,
  channel TEXT NOT NULL,
  recipient TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('pending', 'sending', 'sent', 'failed', 'unknown')),
  claim_token TEXT,
  claimed_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE (tenant_id, deadline_id, due_date, threshold_days, channel, recipient)
)
"""

_KPI_DDL = """
CREATE TABLE IF NOT EXISTS kpi_snapshots (
  tenant_id TEXT NOT NULL,
  month TEXT NOT NULL,
  taken_on TEXT NOT NULL,
  active_count INTEGER NOT NULL,
  overdue_count INTEGER NOT NULL,
  due_soon_count INTEGER NOT NULL,
  PRIMARY KEY (tenant_id, month)
)
"""

_USAGE_DDL = """
CREATE TABLE IF NOT EXISTS model_usage (
  tenant_id TEXT NOT NULL,
  period TEXT NOT NULL,
  kind TEXT NOT NULL,
  used INTEGER NOT NULL CHECK (used >= 0),
  PRIMARY KEY (tenant_id, period, kind)
)
"""

_LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS erasure_ledger (
  id TEXT PRIMARY KEY,
  tenant_id TEXT NOT NULL,
  subject_kind TEXT NOT NULL CHECK (subject_kind IN ('user', 'recipient')),
  alias TEXT NOT NULL,
  requested_by TEXT NOT NULL,
  erased_at TEXT NOT NULL,
  counts_json TEXT NOT NULL
)
"""

_DDL = ";".join((_PAGES_DDL, _PROFILE_DDL, _CONVERSATIONS_DDL, _RECIPIENTS_DDL, _ALERT_LOG_DDL, _OUTBOX_DDL,
                 _KPI_DDL, _LEDGER_DDL, _USAGE_DDL)) + """;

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

CREATE TRIGGER IF NOT EXISTS erasure_ledger_no_update BEFORE UPDATE ON erasure_ledger
BEGIN SELECT RAISE(ABORT, 'erasure_ledger is append-only'); END;

CREATE TRIGGER IF NOT EXISTS erasure_ledger_no_delete BEFORE DELETE ON erasure_ledger
BEGIN SELECT RAISE(ABORT, 'erasure_ledger is append-only'); END;

CREATE INDEX IF NOT EXISTS ix_extraction_records_doc ON extraction_records(document_id, schema_name, position);
CREATE INDEX IF NOT EXISTS ix_review_events_reviewer ON review_events(tenant_id, reviewer_id);
CREATE INDEX IF NOT EXISTS ix_erasure_ledger_tenant ON erasure_ledger(tenant_id, erased_at);
CREATE INDEX IF NOT EXISTS ix_review_events_doc ON review_events(tenant_id, document_id, reviewed_at);
CREATE INDEX IF NOT EXISTS ix_jobs_tenant_created ON jobs(tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_alert_outbox_claim ON alert_outbox(tenant_id, claim_token);
"""


def _needs_pages_upgrade(conn: sqlite3.Connection) -> bool:
    """True for the known legacy layout. Any other layout without the current columns is refused, never guessed."""
    columns = table_columns(conn, "document_pages")
    if _ADDED_PAGE_COLUMNS <= columns:
        return False
    if columns != _LEGACY_PAGE_COLUMNS:
        raise RuntimeError(f"{_REFUSED}: unknown layout with columns {', '.join(sorted(columns))}")
    return True


def _legacy_page(row: sqlite3.Row) -> Dict[str, Any]:
    page: Dict[str, Any] = {"page_number": row["page_number"], "text": row["text"]}
    scanned = row["is_scanned"]
    if scanned is not None:
        if not isinstance(scanned, int) or scanned not in (0, 1):
            raise ValueError("is_scanned must be 0, 1 or NULL")
        page["is_scanned"] = bool(scanned)
    return page


def _copy_legacy_pages(conn: sqlite3.Connection) -> Tuple[int, int]:
    """Copy the renamed legacy rows into `document_pages`; returns (copied, evicted). Raises for a page without a
    document, a document without a tenant, or a value the current table cannot hold as stored. Messages name the
    document id, never page content."""
    try:
        found: List[sqlite3.Row] = conn.execute(
            "SELECT p.document_id, p.page_number, p.text, p.is_scanned, d.id AS found_id, d.tenant_id, d.removed_at "
            f"FROM {LEGACY_PAGES_TABLE} p LEFT JOIN documents d ON d.id = p.document_id "
            "ORDER BY p.document_id, p.page_number"
        ).fetchall()
    except sqlite3.OperationalError:
        # the driver's message for undecodable text quotes the stored value
        raise RuntimeError(f"{_REFUSED}: the legacy rows cannot be read") from None
    copied = evicted = 0
    for document_id, group in itertools.groupby(found, key=lambda r: r["document_id"]):
        pages = list(group)
        first = pages[0]
        if first["found_id"] is None:
            raise RuntimeError(f"{_REFUSED}: pages of {document_id!r} have no document")
        if first["removed_at"] is not None:           # a removed document is evicted, also from the retained copy
            conn.execute(f"DELETE FROM {LEGACY_PAGES_TABLE} WHERE document_id = ?", (document_id,))
            evicted += len(pages)
            continue
        tenant = first["tenant_id"]
        if not isinstance(tenant, str) or not tenant.strip():
            raise RuntimeError(f"{_REFUSED}: document {document_id!r} has no tenant")
        try:
            prepared = prepare.pages([_legacy_page(p) for p in pages])
        except ValueError as exc:
            raise RuntimeError(f"{_REFUSED}: document {document_id!r}: {exc}") from None
        conn.executemany(
            "INSERT INTO document_pages (tenant_id, document_id, page_index, page_number, text, extra_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [(tenant, document_id, index, number, text, extra) for index, number, text, extra in prepared],
        )
        copied += len(prepared)
    return copied, evicted


def _upgrade_legacy_pages(conn: sqlite3.Connection) -> None:
    """Rename, create and copy as one transaction. The layout is checked again under the write lock, so two processes
    that start together cannot both upgrade."""
    if not _needs_pages_upgrade(conn):
        return
    conn.execute("BEGIN IMMEDIATE")
    if not _needs_pages_upgrade(conn):
        return
    if table_columns(conn, LEGACY_PAGES_TABLE):
        raise RuntimeError(f"{_REFUSED}: {LEGACY_PAGES_TABLE} already exists and is never overwritten")
    conn.execute(f"ALTER TABLE document_pages RENAME TO {LEGACY_PAGES_TABLE}")
    conn.execute(_PAGES_DDL)
    copied, evicted = _copy_legacy_pages(conn)
    logger.info("legacy_pages_upgraded copied=%d evicted_removed=%d", copied, evicted)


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
        add_column(conn, "documents", "tenant_id", "TEXT")
        add_column(conn, "documents", "removed_at", "TEXT")
        add_column(conn, "deadlines", "tenant_id", "TEXT")
        conn.executescript(_DDL)
        conn.execute("CREATE INDEX IF NOT EXISTS ix_documents_tenant ON documents(tenant_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_deadlines_tenant ON deadlines(tenant_id)")
        conn.execute("UPDATE documents SET tenant_id = ? WHERE tenant_id IS NULL", (tenant,))
        conn.execute("UPDATE deadlines SET tenant_id = ? WHERE tenant_id IS NULL", (tenant,))
        scope_conversations(conn, tenant)
        scope_alert_log(conn, tenant)                   # after the deadlines are stamped
        conn.commit()                                   # pages take their tenant from the stamped documents
        _upgrade_legacy_pages(conn)
        conn.commit()                                   # a table rebuild runs in a transaction of its own
        upgrade_company_profile(conn, tenant, _PROFILE_DDL)
        upgrade_recipients(conn, tenant, _RECIPIENTS_DDL)
