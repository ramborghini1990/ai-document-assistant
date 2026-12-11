"""SQLite -> PostgreSQL migration, source side (ADR 0005).

The file is opened read-only (`mode=ro`) and every table is read inside one transaction, so the snapshot is consistent.
Nothing is written, migrated or created: a missing file, table or column is an error, never an empty migration. Rows
come in `rowid` order, which is what orders rows that share a timestamp.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Dict, List

from app.storage.errors import MigrationError
from app.storage.migration_plan import TABLES, Row

_UPGRADE_HINT = ("start the application once on SQLite (DATABASE_URL unset), or run "
                 "app.services.bootstrap.ensure_schema() with DATABASE_URL unset, then migrate again")

_SELECTS: Dict[str, str] = {
    "users": "SELECT id, created_at FROM users ORDER BY rowid",
    "documents": "SELECT id, tenant_id, user_id, filename, uploaded_at, removed_at FROM documents ORDER BY rowid",
    "document_pages": "SELECT tenant_id, document_id, page_index, page_number, text, extra_json FROM document_pages "
                      "ORDER BY rowid",
    "extraction_results": "SELECT tenant_id, document_id, schema_name, module_id, errors_json, processed_json, saved_at "
                          "FROM extraction_results ORDER BY rowid",
    "extraction_records": "SELECT id, tenant_id, document_id, schema_name, position, record_key, source_page, "
                          "record_json FROM extraction_records ORDER BY rowid",
    "review_events": "SELECT id, tenant_id, document_id, module_id, schema_name, record_key, source_page, field_name, "
                     "old_json, new_json, reviewer_id, reviewed_at, reason FROM review_events ORDER BY rowid",
    "deadlines": "SELECT id, tenant_id, module_id, schema_name, field_name, description, due_date, thresholds, "
                 "source_document, source_page, source_document_id, active, created_at FROM deadlines ORDER BY rowid",
    "jobs": "SELECT id, tenant_id, kind, status, requested_by, params_json, progress_done, progress_total, "
            "result_json, error_code, error_message, created_at, started_at, heartbeat_at, finished_at "
            "FROM jobs ORDER BY rowid",
    "company_profile": "SELECT tenant_id, company_name, vat_number, address, rsga_name, technical_director, updated_at "
                       "FROM company_profile ORDER BY rowid",
    "conversations": "SELECT id, tenant_id, user_id, document_id, created_at FROM conversations ORDER BY rowid",
    "messages": "SELECT id, tenant_id, conversation_id, role, content, created_at FROM messages ORDER BY rowid",
    "alert_recipients": "SELECT id, tenant_id, channel, address, active FROM alert_recipients ORDER BY rowid",
    "alert_log": "SELECT id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, error, "
                 "sent_at FROM alert_log ORDER BY rowid",
    "alert_outbox": "SELECT id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, "
                    "claim_token, claimed_at, attempts, last_error, created_at, updated_at FROM alert_outbox "
                    "ORDER BY rowid",
    "kpi_snapshots": "SELECT tenant_id, month, taken_on, active_count, overdue_count, due_soon_count "
                     "FROM kpi_snapshots ORDER BY rowid",
    "model_usage": "SELECT tenant_id, period, kind, used FROM model_usage ORDER BY rowid",
    "erasure_ledger": "SELECT id, tenant_id, subject_kind, alias, requested_by, erased_at, counts_json "
                      "FROM erasure_ledger ORDER BY rowid",
}


def _check_shape(conn: sqlite3.Connection) -> None:
    for spec in TABLES:
        present = {str(r["name"]) for r in conn.execute("SELECT name FROM pragma_table_info(?)", (spec.name,))}
        if not present:
            raise MigrationError(f"source table '{spec.name}' is missing: {_UPGRADE_HINT}")
        missing = [c.name for c in spec.columns if c.name not in present and (spec.name, c.name) != ("users", "tenant_id")]
        if missing:
            raise MigrationError(f"source table '{spec.name}' lacks column(s) {', '.join(missing)}: {_UPGRADE_HINT}")


def read_source(path: str) -> Dict[str, List[Row]]:
    """Every row of every migrated table, as stored. Raises `MigrationError` when the file cannot be read as it is."""
    file = Path(path)
    if not file.is_file():
        raise MigrationError(f"source database not found: {file} (set ASSISTANT_DB_PATH)")
    try:
        conn = sqlite3.connect(f"{file.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            conn.isolation_level = None
            conn.execute("BEGIN")                                   # one read transaction: one consistent snapshot
            _check_shape(conn)
            found: Dict[str, List[Row]] = {}
            for spec in TABLES:
                found[spec.name] = [dict(r) for r in conn.execute(_SELECTS[spec.name])]
            return found
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # the driver's message can quote a stored value (undecodable text): only its type is reported
        raise MigrationError(f"cannot read the source database {file}: {type(exc).__name__}") from exc
