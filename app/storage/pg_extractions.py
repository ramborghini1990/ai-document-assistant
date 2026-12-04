"""PostgreSQL `ExtractionRepository`: same contract as `sqlite_extractions.py`."""
from __future__ import annotations

from typing import List, Optional

from app.domain.models import ExtractionResult
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.pg_connection import Connect, connection, tenant_session
from app.storage.pg_documents import require_live
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


class PostgresExtractionRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def save_result(self, document_id: str, result: ExtractionResult, *,
                    tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("save_result", "document_id", document_id)
        if not isinstance(result, ExtractionResult):
            raise ValueError("result must be an ExtractionResult")
        schema = require_text("save_result", "schema", result.schema)
        prepared = prepare.records(document_id, result)
        errors, processed = prepare.result_head(result)
        saved_at = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            require_live(db, document_id, tenant)              # the lock also serialises two saves of one document
            scope = (document_id, schema, tenant)
            db.execute("DELETE FROM extraction_records WHERE document_id = %s AND schema_name = %s AND tenant_id = %s",
                       scope)
            db.execute("DELETE FROM extraction_results WHERE document_id = %s AND schema_name = %s AND tenant_id = %s",
                       scope)
            db.execute(
                "INSERT INTO extraction_results (tenant_id, document_id, schema_name, module_id, errors_json, "
                "processed_json, saved_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                (tenant, document_id, schema, result.module_id, errors, processed, saved_at))
            if prepared:
                db.executemany(
                    "INSERT INTO extraction_records (id, tenant_id, document_id, schema_name, position, record_key, "
                    "source_page, record_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    [(rid, tenant, document_id, schema, pos, key, page, payload)
                     for rid, pos, key, page, payload in prepared])

    def load_result(self, document_id: str, schema: str, *,
                    tenant_id: Optional[str] = None) -> Optional[ExtractionResult]:
        tenant = resolve_tenant(tenant_id)
        require_text("load_result", "document_id", document_id)
        require_text("load_result", "schema", schema)
        with tenant_session(self._connect, tenant) as db:
            # one statement, hence one snapshot: head and records always belong to the same save
            found = db.execute(
                "SELECT r.module_id, r.errors_json, r.processed_json, c.id, c.record_json "
                "FROM extraction_results r LEFT JOIN extraction_records c "
                "ON c.tenant_id = r.tenant_id AND c.document_id = r.document_id AND c.schema_name = r.schema_name "
                "WHERE r.document_id = %s AND r.schema_name = %s AND r.tenant_id = %s ORDER BY c.position ASC",
                (document_id, schema, tenant)).fetchall()
        if not found:
            return None
        return rows.to_result(document_id, schema, found[0], [r for r in found if r["id"] is not None])

    def list_schemas(self, document_id: str, *, tenant_id: Optional[str] = None) -> List[str]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_schemas", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            found = db.execute(
                "SELECT schema_name FROM extraction_results WHERE document_id = %s AND tenant_id = %s "
                "ORDER BY schema_name ASC", (document_id, tenant)).fetchall()
        return [str(r["schema_name"]) for r in found]

    def delete_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("delete_for_document", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            db.execute("DELETE FROM extraction_records WHERE document_id = %s AND tenant_id = %s",
                       (document_id, tenant))
            cursor = db.execute("DELETE FROM extraction_results WHERE document_id = %s AND tenant_id = %s",
                                (document_id, tenant))
            return int(cursor.rowcount)
