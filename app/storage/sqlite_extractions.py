"""SQLite `ExtractionRepository`: one `ExtractionResult` per (tenant, document, schema), stored as given."""
from __future__ import annotations

import json
import uuid
from typing import Any, List, Optional, Tuple

from app.domain.models import ExtractionResult, Record
from app.storage.clock import Clock, format_timestamp, system_clock
from app.storage.connection import connection
from app.storage.errors import NotFound
from app.storage.tenancy import resolve_tenant
from app.storage.validation import require_text


def _dumps(owner: str, value: Any) -> str:
    try:
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{owner} is not JSON-serialisable: {exc}") from None


def _prepare_records(document_id: str, result: ExtractionResult) -> List[Tuple[str, int, Optional[str], Optional[int], str]]:
    """Validate every record before anything is written; returns (id, position, record_key, page, json)."""
    rows: List[Tuple[str, int, Optional[str], Optional[int], str]] = []
    for index, record in enumerate(result.records):
        if not isinstance(record, Record):
            raise ValueError(f"records[{index}] must be a Record")
        if record.source_document_id is None:
            raise ValueError(f"records[{index}].source_document_id is missing: stamp the upload id before saving")
        if record.source_document_id != document_id:
            raise ValueError(f"records[{index}].source_document_id does not match document_id {document_id!r}")
        payload = _dumps(f"records[{index}]", record.to_dict())
        rows.append((str(uuid.uuid4()), index, record.record_key, record.source_page, payload))
    return rows


class SqliteExtractionRepository:
    def __init__(self, clock: Clock = system_clock) -> None:
        self._clock = clock

    def save_result(self, document_id: str, result: ExtractionResult, *,
                    tenant_id: Optional[str] = None) -> None:
        tenant = resolve_tenant(tenant_id)
        require_text("save_result", "document_id", document_id)
        if not isinstance(result, ExtractionResult):
            raise ValueError("result must be an ExtractionResult")
        schema = require_text("save_result", "schema", result.schema)
        rows = _prepare_records(document_id, result)
        errors = None if result.errors is None else _dumps("errors", dict(result.errors))
        processed = None if result.processed_documents is None else _dumps(
            "processed_documents", list(result.processed_documents))
        saved_at = format_timestamp(self._clock())
        with connection() as conn:
            doc = conn.execute("SELECT removed_at FROM documents WHERE id = ? AND tenant_id = ?",
                               (document_id, tenant)).fetchone()
            if doc is None or doc["removed_at"] is not None:
                raise NotFound(f"document {document_id!r} not found")
            scope = (document_id, schema, tenant)
            conn.execute("DELETE FROM extraction_records WHERE document_id = ? AND schema_name = ? AND tenant_id = ?",
                         scope)
            conn.execute("DELETE FROM extraction_results WHERE document_id = ? AND schema_name = ? AND tenant_id = ?",
                         scope)
            conn.execute(
                "INSERT INTO extraction_results (tenant_id, document_id, schema_name, module_id, errors_json, "
                "processed_json, saved_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tenant, document_id, schema, result.module_id, errors, processed, saved_at),
            )
            conn.executemany(
                "INSERT INTO extraction_records (id, tenant_id, document_id, schema_name, position, record_key, "
                "source_page, record_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [(rid, tenant, document_id, schema, pos, key, page, payload) for rid, pos, key, page, payload in rows],
            )

    def load_result(self, document_id: str, schema: str, *,
                    tenant_id: Optional[str] = None) -> Optional[ExtractionResult]:
        tenant = resolve_tenant(tenant_id)
        require_text("load_result", "document_id", document_id)
        require_text("load_result", "schema", schema)
        scope = (document_id, schema, tenant)
        with connection() as conn:
            head = conn.execute(
                "SELECT module_id, errors_json, processed_json FROM extraction_results "
                "WHERE document_id = ? AND schema_name = ? AND tenant_id = ?", scope).fetchone()
            if head is None:
                return None
            rows = conn.execute(
                "SELECT id, record_json FROM extraction_records "
                "WHERE document_id = ? AND schema_name = ? AND tenant_id = ? ORDER BY position ASC", scope).fetchall()
        records: List[Record] = []
        for row in rows:
            owner = f"extraction_records[{row['id']}]"
            try:
                records.append(Record.from_dict(json.loads(row["record_json"])))
            except ValueError as exc:                  # json.JSONDecodeError is a ValueError too
                raise ValueError(f"{owner}: {exc}") from None
        try:
            errors = None if head["errors_json"] is None else json.loads(head["errors_json"])
            processed = None if head["processed_json"] is None else tuple(json.loads(head["processed_json"]))
        except (ValueError, TypeError) as exc:
            raise ValueError(f"extraction_results[{document_id}/{schema}]: {exc}") from None
        return ExtractionResult(schema=schema, module_id=head["module_id"], records=tuple(records),
                                errors=errors, processed_documents=processed)

    def list_schemas(self, document_id: str, *, tenant_id: Optional[str] = None) -> List[str]:
        tenant = resolve_tenant(tenant_id)
        require_text("list_schemas", "document_id", document_id)
        with connection() as conn:
            return [str(r["schema_name"]) for r in conn.execute(
                "SELECT schema_name FROM extraction_results WHERE document_id = ? AND tenant_id = ? "
                "ORDER BY schema_name ASC", (document_id, tenant))]

    def delete_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        tenant = resolve_tenant(tenant_id)
        require_text("delete_for_document", "document_id", document_id)
        with connection() as conn:
            conn.execute("DELETE FROM extraction_records WHERE document_id = ? AND tenant_id = ?", (document_id, tenant))
            cur = conn.execute("DELETE FROM extraction_results WHERE document_id = ? AND tenant_id = ?",
                               (document_id, tenant))
            return int(cur.rowcount)
