"""SQLite -> PostgreSQL migration, target side (ADR 0005).

Add-only: reads and plain inserts inside the caller's transaction, one literal statement per table. `seq` is left to
the identity column, so insertion order is the source `rowid` order. The `BYTEA_COLUMNS` (page text, message content)
are converted here and nowhere else in the migration.

Row-level security (ADR 0010): the target shows and accepts the rows of one tenant at a time, so each insert is bound
to the tenant of its row and each read is repeated for every tenant of the source. A tenant that exists only in the
target is not seen by the comparison; a row of it that holds a source id or key still refuses the insert.
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Set, Tuple

from app.storage.errors import MigrationRolledBack
from app.storage.migration_plan import BYTEA_COLUMNS, SPECS, TABLES, Lookup, Row
from app.storage.pg_connection import PgSession, bind_tenant

_LOCK_KEY = 4_071_202_613                                    # one migration at a time (the schema setup has its own)

INSERTS: Mapping[str, str] = {
    "users": "INSERT INTO users (tenant_id, id, created_at) VALUES (%s, %s, %s) "
             "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "documents": "INSERT INTO documents (id, tenant_id, user_id, filename, uploaded_at, removed_at) "
                 "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "document_pages": "INSERT INTO document_pages (tenant_id, document_id, page_index, page_number, text_utf8, "
                      "extra_json) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "extraction_results": "INSERT INTO extraction_results (tenant_id, document_id, schema_name, module_id, "
                          "errors_json, processed_json, saved_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                          "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "extraction_records": "INSERT INTO extraction_records (id, tenant_id, document_id, schema_name, position, "
                          "record_key, source_page, record_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                          "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "review_events": "INSERT INTO review_events (id, tenant_id, document_id, module_id, schema_name, record_key, "
                     "source_page, field_name, old_json, new_json, reviewer_id, reviewed_at, reason) "
                     "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                     "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "deadlines": "INSERT INTO deadlines (id, tenant_id, module_id, schema_name, field_name, description, due_date, "
                 "thresholds, source_document, source_page, source_document_id, active, created_at) "
                 "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                 "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "jobs": "INSERT INTO jobs (id, tenant_id, kind, status, requested_by, params_json, progress_done, progress_total, "
            "result_json, error_code, error_message, created_at, started_at, heartbeat_at, finished_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "company_profile": "INSERT INTO company_profile (tenant_id, company_name, vat_number, address, rsga_name, "
                       "technical_director, updated_at) VALUES (%s, %s, %s, %s, %s, %s, %s) "
                       "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "conversations": "INSERT INTO conversations (id, tenant_id, user_id, document_id, created_at) "
                     "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "messages": "INSERT INTO messages (id, tenant_id, conversation_id, role, content_utf8, created_at) "
                "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "alert_recipients": "INSERT INTO alert_recipients (id, tenant_id, channel, address, active) "
                        "VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "alert_log": "INSERT INTO alert_log (id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, "
                 "status, error, sent_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                 "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "alert_outbox": "INSERT INTO alert_outbox (id, tenant_id, deadline_id, due_date, threshold_days, channel, "
                    "recipient, status, claim_token, claimed_at, attempts, last_error, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "kpi_snapshots": "INSERT INTO kpi_snapshots (tenant_id, month, taken_on, active_count, overdue_count, "
                     "due_soon_count) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "model_usage": "INSERT INTO model_usage (tenant_id, period, kind, used) VALUES (%s, %s, %s, %s) "
                   "ON CONFLICT DO NOTHING RETURNING 1 AS stored",
    "erasure_ledger": "INSERT INTO erasure_ledger (id, tenant_id, subject_kind, alias, requested_by, erased_at, "
                      "counts_json) VALUES (%s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING 1 AS stored",
}

# table -> (statement, the `Lookup` fields that are its parameters, before the tenant it is read as)
_SELECTS: Mapping[str, Tuple[str, Tuple[str, ...]]] = {
    "users": ("SELECT tenant_id, id, created_at FROM users WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "documents": ("SELECT id, tenant_id, user_id, filename, uploaded_at, removed_at FROM documents "
                  "WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "document_pages": ("SELECT tenant_id, document_id, page_index, page_number, text_utf8, extra_json "
                       "FROM document_pages WHERE (document_id = ANY(%s::text[])) AND tenant_id = %s",
                       ("document_ids",)),
    "extraction_results": ("SELECT tenant_id, document_id, schema_name, module_id, errors_json, processed_json, "
                           "saved_at FROM extraction_results WHERE (document_id = ANY(%s::text[])) AND tenant_id = %s",
                           ("document_ids",)),
    "extraction_records": ("SELECT id, tenant_id, document_id, schema_name, position, record_key, source_page, "
                           "record_json FROM extraction_records "
                           "WHERE (id = ANY(%s::text[]) OR document_id = ANY(%s::text[])) AND tenant_id = %s",
                           ("ids", "document_ids")),
    "review_events": ("SELECT id, tenant_id, document_id, module_id, schema_name, record_key, source_page, "
                      "field_name, old_json, new_json, reviewer_id, reviewed_at, reason FROM review_events "
                      "WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "deadlines": ("SELECT id, tenant_id, module_id, schema_name, field_name, description, due_date, thresholds, "
                  "source_document, source_page, source_document_id, active, created_at FROM deadlines "
                  "WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "jobs": ("SELECT id, tenant_id, kind, status, requested_by, params_json, progress_done, progress_total, "
             "result_json, error_code, error_message, created_at, started_at, heartbeat_at, finished_at FROM jobs "
             "WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "company_profile": ("SELECT tenant_id, company_name, vat_number, address, rsga_name, technical_director, "
                        "updated_at FROM company_profile WHERE (tenant_id = ANY(%s::text[])) AND tenant_id = %s",
                        ("ids",)),
    "conversations": ("SELECT id, tenant_id, user_id, document_id, created_at FROM conversations "
                      "WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "messages": ("SELECT id, tenant_id, conversation_id, role, content_utf8, created_at FROM messages "
                 "WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "alert_recipients": ("SELECT id, tenant_id, channel, address, active FROM alert_recipients "
                         "WHERE (id = ANY(%s::text[]) OR tenant_id = ANY(%s::text[])) AND tenant_id = %s",
                         ("ids", "scope")),
    "alert_log": ("SELECT id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, error, "
                  "sent_at FROM alert_log WHERE (id = ANY(%s::text[]) OR deadline_id = ANY(%s::text[])) "
                  "AND tenant_id = %s", ("ids", "scope")),
    "alert_outbox": ("SELECT id, tenant_id, deadline_id, due_date, threshold_days, channel, recipient, status, "
                     "claim_token, claimed_at, attempts, last_error, created_at, updated_at FROM alert_outbox "
                     "WHERE (id = ANY(%s::text[]) OR deadline_id = ANY(%s::text[])) AND tenant_id = %s",
                     ("ids", "scope")),
    "kpi_snapshots": ("SELECT tenant_id, month, taken_on, active_count, overdue_count, due_soon_count "
                      "FROM kpi_snapshots WHERE (tenant_id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "model_usage": ("SELECT tenant_id, period, kind, used FROM model_usage "
                    "WHERE (tenant_id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
    "erasure_ledger": ("SELECT id, tenant_id, subject_kind, alias, requested_by, erased_at, counts_json "
                       "FROM erasure_ledger WHERE (id = ANY(%s::text[])) AND tenant_id = %s", ("ids",)),
}


def _portable(table: str, stored: Mapping[str, Any]) -> Row:
    row = dict(stored)
    if table in BYTEA_COLUMNS:
        name, column = BYTEA_COLUMNS[table]
        row[name] = bytes(row.pop(column)).decode("utf-8")
    return row


class PostgresMigrationTarget:
    """The target inside one open transaction; committing or rolling back belongs to the caller."""

    def __init__(self, db: PgSession) -> None:
        self._db = db

    def set_read_only(self) -> None:
        """Must be the first statement of the transaction: a dry run cannot write even by mistake."""
        self._db.execute("SET TRANSACTION READ ONLY")

    def lock(self) -> None:
        self._db.execute("SELECT pg_advisory_xact_lock(%s)", (_LOCK_KEY,))

    def present_tables(self) -> Set[str]:
        found: Set[str] = set()
        for spec in TABLES:
            row = self._db.execute("SELECT to_regclass(%s)::text AS found", (spec.name,)).fetchone()
            if row is not None and row["found"] is not None:
                found.add(spec.name)
        return found

    def fetch(self, table: str, wanted: Lookup) -> List[Row]:
        query, names = _SELECTS[table]
        values: Dict[str, List[str]] = {
            "ids": list(wanted.ids), "document_ids": list(wanted.document_ids), "scope": list(wanted.scope)}
        if not any(values[n] for n in names):
            return []
        found: List[Row] = []
        for tenant in wanted.tenants:
            bind_tenant(self._db, tenant)
            stored = self._db.execute(query, [*(values[n] for n in names), tenant]).fetchall()
            found.extend(_portable(table, r) for r in stored)
        return found

    def insert(self, table: str, row: Mapping[str, Any]) -> None:
        values = [row[c.name] for c in SPECS[table].columns]
        if table in BYTEA_COLUMNS:
            encoded = BYTEA_COLUMNS[table][0]
            values = [v.encode("utf-8") if c.name == encoded else v for c, v in zip(SPECS[table].columns, values)]
        bind_tenant(self._db, str(row["tenant_id"]))
        if self._db.execute(INSERTS[table], values).fetchone() is None:
            # written after it was compared, or held by a tenant the comparison cannot see: everything rolls back
            raise MigrationRolledBack(f"a row of '{table}' was refused by the target: its id or key is already taken, by "
                                      "a writer that is still running (stop every writer and run it again) or by a "
                                      "tenant that the source does not have")
