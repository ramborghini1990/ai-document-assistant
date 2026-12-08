"""PostgreSQL `ExtractionRepository`: same contract as `sqlite_extractions.py`."""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence

from app.domain.models import ExtractionResult
from app.storage import prepare, rows
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.errors import ResultConflict
from app.storage.pg_connection import Connect, PgSession, connection, tenant_session
from app.storage.pg_documents import require_live
from app.storage.pg_reviews import insert_events
from app.storage.protocols import ResultWrite, ReviewEvent
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def read_result(db: PgSession, document_id: str, schema: str, tenant: str) -> Optional[ExtractionResult]:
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


def _schemas(db: PgSession, document_id: str, tenant: str) -> List[str]:
    found = db.execute(
        "SELECT schema_name FROM extraction_results WHERE document_id = %s AND tenant_id = %s "
        "ORDER BY schema_name ASC", (document_id, tenant)).fetchall()
    return [str(r["schema_name"]) for r in found]


def read_results(db: PgSession, document_id: str, tenant: str) -> Dict[str, ExtractionResult]:
    """Every stored result of the document, by schema, inside the caller's transaction."""
    found = {schema: read_result(db, document_id, schema, tenant) for schema in _schemas(db, document_id, tenant)}
    return {schema: stored for schema, stored in found.items() if stored is not None}


def _write_result(db: PgSession, tenant: str, prepared: prepare.PreparedResult, saved_at: str) -> None:
    """Replace one (document, schema); the caller holds the lock on the document row."""
    scope = (prepared.document_id, prepared.schema, tenant)
    db.execute("DELETE FROM extraction_records WHERE document_id = %s AND schema_name = %s AND tenant_id = %s",
               scope)
    db.execute("DELETE FROM extraction_results WHERE document_id = %s AND schema_name = %s AND tenant_id = %s",
               scope)
    db.execute(
        "INSERT INTO extraction_results (tenant_id, document_id, schema_name, module_id, errors_json, "
        "processed_json, saved_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (tenant, prepared.document_id, prepared.schema, prepared.module_id, prepared.errors, prepared.processed,
         saved_at))
    if prepared.records:
        db.executemany(
            "INSERT INTO extraction_records (id, tenant_id, document_id, schema_name, position, record_key, "
            "source_page, record_json) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            [(rid, tenant, prepared.document_id, prepared.schema, pos, key, page, payload)
             for rid, pos, key, page, payload in prepared.records])


class PostgresExtractionRepository:
    def __init__(self, clock: Clock = system_clock, connect: Connect = connection) -> None:
        self._clock = clock
        self._connect = connect

    def save_result(self, document_id: str, result: ExtractionResult, *,
                    tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        prepared = prepare.extraction_result("save_result", document_id, result)
        saved_at = format_timestamp(self._clock())
        with tenant_session(self._connect, tenant) as db:
            require_live(db, document_id, tenant)              # the lock also serialises two saves of one document
            _write_result(db, tenant, prepared, saved_at)

    def replace_results(self, writes: Sequence[ResultWrite], *, reviewer_id: str = "",
                        tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        tenant = resolve_tenant(tenant_id)
        prepared = prepare.result_writes(writes, reviewer_id)
        stamp = format_timestamp(self._clock())
        events: List[ReviewEvent] = []
        with tenant_session(self._connect, tenant) as db:
            for document_id in sorted({w.result.document_id for w in prepared}):    # one lock order for all writers
                require_live(db, document_id, tenant)
            for write in prepared:                       # every comparison first: a conflict writes nothing at all
                stored = read_result(db, write.result.document_id, write.result.schema, tenant)
                if prepare.snapshot(stored) != write.expected:
                    raise ResultConflict(f"the {write.result.schema!r} result of document "
                                         f"{write.result.document_id!r} changed since it was read")
            for write in prepared:
                if write.edits:
                    events += insert_events(db, tenant, write.result.document_id, write.edits, reviewer_id, stamp)
                _write_result(db, tenant, write.result, stamp)
        return events

    def load_result(self, document_id: str, schema: str, *,
                    tenant_id: Optional[str] = None) -> Optional[ExtractionResult]:
        tenant = resolve_tenant(tenant_id)
        require_text("load_result", "document_id", document_id)
        require_text("load_result", "schema", schema)
        with tenant_session(self._connect, tenant) as db:
            return read_result(db, document_id, schema, tenant)

    def list_schemas(self, document_id: str, *, tenant_id: Optional[str] = None) -> List[str]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_schemas", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            return _schemas(db, document_id, tenant)

    def delete_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("delete_for_document", "document_id", document_id)
        with tenant_session(self._connect, tenant) as db:
            db.execute("DELETE FROM extraction_records WHERE document_id = %s AND tenant_id = %s",
                       (document_id, tenant))
            cursor = db.execute("DELETE FROM extraction_results WHERE document_id = %s AND tenant_id = %s",
                                (document_id, tenant))
            return int(cursor.rowcount)
