"""Row -> value mappers shared by every repository backend. A row is anything subscriptable by column name
(`sqlite3.Row`, a PostgreSQL dict row). Reads are strict: a corrupt column raises `ValueError` naming the row."""
from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol

from app.domain.jobs import JobStatus
from app.domain.models import ExtractionResult, FieldValue, Record
from app.storage.protocols import ReviewEvent, StoredDeadline, StoredDocument, StoredJob

DOCUMENT_COLUMNS = "id, tenant_id, user_id, filename, uploaded_at, removed_at"
DEADLINE_COLUMNS = ("id, tenant_id, module_id, schema_name, field_name, description, due_date, thresholds, active, "
                    "created_at, source_document, source_page, source_document_id")
REVIEW_COLUMNS = ("id, tenant_id, document_id, module_id, schema_name, record_key, source_page, field_name, old_json, "
                  "new_json, reviewer_id, reviewed_at, reason")
JOB_COLUMNS = ("id, tenant_id, kind, status, requested_by, params_json, progress_done, progress_total, result_json, "
               "error_code, error_message, created_at, started_at, heartbeat_at, finished_at")


class Row(Protocol):
    def __getitem__(self, key: str, /) -> Any: ...


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def _number(value: Any) -> Optional[int]:
    return None if value is None else int(value)


def to_document(row: Row) -> StoredDocument:
    return StoredDocument(
        document_id=str(row["id"]), tenant_id=str(row["tenant_id"]), user_id=str(row["user_id"]),
        filename=str(row["filename"]), uploaded_at=str(row["uploaded_at"]), removed_at=_text(row["removed_at"]),
    )


def to_page(page_number: Any, text: str, extra_json: str) -> Mapping[str, Any]:
    page: Dict[str, Any] = json.loads(extra_json)
    page["page_number"] = int(page_number)
    page["text"] = text
    return page


def to_result(document_id: str, schema: str, head: Row, record_rows: Iterable[Row]) -> ExtractionResult:
    """`head` carries module_id, errors_json, processed_json; each record row carries id and record_json, in order."""
    found: List[Record] = []
    for row in record_rows:
        owner = f"extraction_records[{row['id']}]"
        try:
            found.append(Record.from_dict(json.loads(row["record_json"])))
        except ValueError as exc:                      # json.JSONDecodeError is a ValueError too
            raise ValueError(f"{owner}: {exc}") from None
    try:
        errors = None if head["errors_json"] is None else json.loads(head["errors_json"])
        processed = None if head["processed_json"] is None else tuple(json.loads(head["processed_json"]))
    except (ValueError, TypeError) as exc:
        raise ValueError(f"extraction_results[{document_id}/{schema}]: {exc}") from None
    return ExtractionResult(schema=schema, module_id=head["module_id"], records=tuple(found),
                            errors=errors, processed_documents=processed)


def to_event(row: Row) -> ReviewEvent:
    owner = f"review_events[{row['id']}]"
    try:
        old = None if row["old_json"] is None else FieldValue.from_dict(json.loads(row["old_json"]))
        new = FieldValue.from_dict(json.loads(row["new_json"]))
    except ValueError as exc:                          # JSONDecodeError is a ValueError too
        raise ValueError(f"{owner}: {exc}") from None
    return ReviewEvent(
        event_id=str(row["id"]), tenant_id=str(row["tenant_id"]), document_id=str(row["document_id"]),
        schema_name=str(row["schema_name"]), field_name=str(row["field_name"]), new_value=new, old_value=old,
        reviewer_id=str(row["reviewer_id"]), reviewed_at=str(row["reviewed_at"]),
        module_id=_text(row["module_id"]), record_key=_text(row["record_key"]),
        source_page=_number(row["source_page"]), reason=_text(row["reason"]),
    )


def to_deadline(row: Row) -> StoredDeadline:
    return StoredDeadline(
        deadline_id=str(row["id"]), tenant_id=str(row["tenant_id"]), module_id=str(row["module_id"]),
        schema_name=str(row["schema_name"]), field_name=str(row["field_name"]), description=str(row["description"]),
        due_date=str(row["due_date"]), thresholds=tuple(int(t) for t in json.loads(row["thresholds"])),
        active=bool(row["active"]), created_at=str(row["created_at"]),
        source_document=_text(row["source_document"]), source_page=_number(row["source_page"]),
        source_document_id=_text(row["source_document_id"]),
    )


def _object(job_id: str, column: str, raw: Optional[str]) -> Optional[Mapping[str, Any]]:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"jobs[{job_id}].{column}: {exc}") from None
    if not isinstance(value, dict):
        raise ValueError(f"jobs[{job_id}].{column} must be a JSON object")
    return MappingProxyType(value)


def to_job(row: Row) -> StoredJob:
    job_id = str(row["id"])
    try:
        status = JobStatus(row["status"])
    except ValueError:
        raise ValueError(f"jobs[{job_id}].status is not a job status: {row['status']!r}") from None
    params = _object(job_id, "params_json", row["params_json"])
    if params is None:
        raise ValueError(f"jobs[{job_id}].params_json is missing")
    return StoredJob(
        job_id=job_id, tenant_id=str(row["tenant_id"]), kind=str(row["kind"]), status=status,
        requested_by=str(row["requested_by"]), params=params, created_at=str(row["created_at"]),
        progress_done=int(row["progress_done"]), progress_total=int(row["progress_total"]),
        result=_object(job_id, "result_json", row["result_json"]),
        error_code=_text(row["error_code"]), error_message=_text(row["error_message"]),
        started_at=_text(row["started_at"]), heartbeat_at=_text(row["heartbeat_at"]),
        finished_at=_text(row["finished_at"]))
