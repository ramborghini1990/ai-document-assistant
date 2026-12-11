"""Row -> value mappers shared by every repository backend. A row is anything subscriptable by column name
(`sqlite3.Row`, a PostgreSQL dict row). Reads are strict: a corrupt column raises `ValueError` naming the row."""
from __future__ import annotations

import json
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Protocol

from app.domain.alerts import AlertKey
from app.domain.jobs import JobStatus
from app.domain.models import ExtractionResult, FieldValue, Record
from app.storage.protocols import (ChunkMatch, ChunkText, LedgerEntry, ReviewEvent, StoredConversation,
                                   StoredDeadline, StoredDocument, StoredJob, StoredKpiSnapshot, StoredMessage,
                                   StoredProfile, StoredRecipient)

DOCUMENT_COLUMNS = "id, tenant_id, user_id, filename, uploaded_at, removed_at"
DEADLINE_COLUMNS = ("id, tenant_id, module_id, schema_name, field_name, description, due_date, thresholds, active, "
                    "created_at, source_document, source_page, source_document_id")
REVIEW_COLUMNS = ("id, tenant_id, document_id, module_id, schema_name, record_key, source_page, field_name, old_json, "
                  "new_json, reviewer_id, reviewed_at, reason")
JOB_COLUMNS = ("id, tenant_id, kind, status, requested_by, params_json, progress_done, progress_total, result_json, "
               "error_code, error_message, created_at, started_at, heartbeat_at, finished_at")
PROFILE_COLUMNS = "tenant_id, company_name, vat_number, address, rsga_name, technical_director, updated_at"
CONVERSATION_COLUMNS = "id, tenant_id, user_id, document_id, created_at"
MESSAGE_COLUMNS = "id, tenant_id, conversation_id, role, content, created_at"
RECIPIENT_COLUMNS = "id, tenant_id, channel, address, active"
ALERT_KEY_COLUMNS = "deadline_id, due_date, threshold_days, channel, recipient"
LEDGER_COLUMNS = "id, tenant_id, subject_kind, alias, requested_by, erased_at, counts_json"
# what an export shows of a subject's rows (ADR 0020): ids, display values and times, never a secret such as a claim token
EXPORT_DOCUMENT_COLUMNS = "id, filename, uploaded_at, removed_at"
EXPORT_CONVERSATION_COLUMNS = "id, document_id, created_at"
EXPORT_MESSAGE_COLUMNS = "id, conversation_id, role, content, created_at"
EXPORT_EVENT_COLUMNS = ("id, document_id, schema_name, record_key, field_name, old_json, new_json, reviewed_at, "
                        "reason")
EXPORT_JOB_COLUMNS = "id, kind, status, created_at, started_at, finished_at"
EXPORT_RECIPIENT_COLUMNS = "id, channel, address, active"
EXPORT_LOG_COLUMNS = "id, deadline_id, due_date, threshold_days, status, error, sent_at"
EXPORT_OUTBOX_COLUMNS = ("id, deadline_id, due_date, threshold_days, status, attempts, last_error, created_at, "
                         "updated_at")
EXPORT_LEDGER_COLUMNS = "id, subject_kind, alias, erased_at"
KPI_COLUMNS = "tenant_id, month, taken_on, active_count, overdue_count, due_soon_count"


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


def to_chunk_match(row: Row, text: str) -> ChunkMatch:
    """`text` is passed apart, as for messages."""
    return ChunkMatch(
        document_id=str(row["document_id"]), filename=str(row["filename"]), page_number=int(row["page_number"]),
        chunk_index=int(row["chunk_index"]), text=text, distance=float(row["distance"]),
    )


def to_chunk_text(row: Row, text: str) -> ChunkText:
    """`text` is passed apart, as for `to_chunk_match`."""
    return ChunkText(
        document_id=str(row["document_id"]), filename=str(row["filename"]), page_number=int(row["page_number"]),
        chunk_index=int(row["chunk_index"]), text=text,
    )


def to_profile(row: Row) -> StoredProfile:
    return StoredProfile(
        tenant_id=str(row["tenant_id"]), company_name=str(row["company_name"]), vat_number=_text(row["vat_number"]),
        address=_text(row["address"]), rsga_name=_text(row["rsga_name"]),
        technical_director=_text(row["technical_director"]), updated_at=_text(row["updated_at"]),
    )


def to_kpi_snapshot(row: Row) -> StoredKpiSnapshot:
    return StoredKpiSnapshot(
        tenant_id=str(row["tenant_id"]), month=str(row["month"]), taken_on=str(row["taken_on"]),
        active=int(row["active_count"]), overdue=int(row["overdue_count"]), due_soon=int(row["due_soon_count"]),
    )


def to_conversation(row: Row) -> StoredConversation:
    return StoredConversation(
        conversation_id=str(row["id"]), tenant_id=str(row["tenant_id"]), user_id=str(row["user_id"]),
        created_at=_text(row["created_at"]), document_id=_text(row["document_id"]),
    )


def to_message(row: Row, content: str) -> StoredMessage:
    """`content` is passed apart: each backend stores it in its own way."""
    return StoredMessage(
        message_id=str(row["id"]), tenant_id=str(row["tenant_id"]), conversation_id=str(row["conversation_id"]),
        role=str(row["role"]), content=content, created_at=_text(row["created_at"]),
    )


def to_recipient(row: Row) -> StoredRecipient:
    return StoredRecipient(recipient_id=str(row["id"]), tenant_id=str(row["tenant_id"]), channel=str(row["channel"]),
                           address=str(row["address"]), active=bool(row["active"]))


def to_ledger_entry(row: Row) -> LedgerEntry:
    try:
        counts = json.loads(row["counts_json"])
        if not isinstance(counts, dict) or not all(isinstance(v, int) for v in counts.values()):
            raise ValueError("not an object of integers")
    except ValueError as exc:
        raise ValueError(f"erasure_ledger[{row['id']}].counts_json is not valid: {exc}") from None
    return LedgerEntry(ledger_id=str(row["id"]), tenant_id=str(row["tenant_id"]), subject_kind=str(row["subject_kind"]),
                       alias=str(row["alias"]), requested_by=str(row["requested_by"]), erased_at=str(row["erased_at"]),
                       counts=MappingProxyType(dict(counts)))


def plain(row: Row, columns: str, **decoded: Any) -> Dict[str, Any]:
    """The listed columns of a row as a plain dict (for an export). A column given in `decoded` takes that value, so a
    backend can pass text it decoded itself, as for `to_message`."""
    names = [c.strip() for c in columns.split(",")]
    return {name: decoded[name] if name in decoded else row[name] for name in names}


def to_alert_key(row: Row) -> AlertKey:
    return AlertKey(deadline_id=str(row["deadline_id"]), due_date=str(row["due_date"]),
                    threshold_days=int(row["threshold_days"]), channel=str(row["channel"]),
                    recipient=str(row["recipient"]))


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
