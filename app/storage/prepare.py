"""Input validation shared by every repository backend. Each function validates a whole input before any
transaction opens and returns the values to store; it rejects, it never repairs or guesses."""
from __future__ import annotations

import json
import math
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from app.domain.alerts import AlertKey, DeliveryState
from app.domain.models import ExtractionResult, FieldValue, Record
from app.storage.protocols import DeadlineWrite, ResultWrite, ReviewEdit
from app.storage.validation import require_text

MAX_LIST_LIMIT = 1000
_PAGE_KEYS = ("page_number", "text")

PageRow = Tuple[int, int, str, str]                                    # page_index, page_number, text, extra_json
ChunkRow = Tuple[str, int, int, bytes, str]                # document_id, chunk_index, page_number, text_utf8, vector
RecordRow = Tuple[str, int, Optional[str], Optional[int], str]         # id, position, record_key, page, record_json


def dumps(owner: str, value: Any) -> str:
    try:
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{owner} is not JSON-serialisable: {exc}") from None


def json_object(owner: str, value: Any) -> str:
    """The JSON text of a mapping; anything else is rejected."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{owner} must be a mapping")
    return dumps(owner, dict(value))


def count(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


def list_limit(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_LIST_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_LIST_LIMIT}")
    return value


def observation_day(value: object) -> str:
    """Exactly `YYYY-MM-DD` and a real calendar date."""
    if isinstance(value, str) and len(value) == 10:
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise ValueError("kpi_snapshot.taken_on must be an ISO date YYYY-MM-DD")


def month(value: object) -> str:
    """Exactly `YYYY-MM` and a real month."""
    if isinstance(value, str) and len(value) == 7:
        try:
            if date.fromisoformat(f"{value}-01").isoformat() == f"{value}-01":
                return value
        except ValueError:
            pass
    raise ValueError("kpi_snapshot.month must be written YYYY-MM")


def usage_period(value: object) -> str:
    """Exactly `YYYY-MM` and a real month."""
    if isinstance(value, str) and len(value) == 7:
        try:
            if date.fromisoformat(f"{value}-01").isoformat() == f"{value}-01":
                return value
        except ValueError:
            pass
    raise ValueError("model_usage.period must be written YYYY-MM")


def usage_change(period: object, kind: object, units: object) -> Tuple[str, str, int]:
    """(period, kind, units) of one change of a usage counter."""
    if isinstance(units, bool) or not isinstance(units, int) or units < 1:
        raise ValueError("model_usage.units must be an integer of at least 1")
    return usage_period(period), require_text("model_usage", "kind", kind), units


def usage_limit(limit: object) -> Optional[int]:
    if limit is None:
        return None
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        raise ValueError("model_usage.limit must be None or a non-negative integer")
    return limit


def kpi_snapshot(taken_on: object, active: object, overdue: object, due_soon: object) -> Tuple[str, str, int, int, int]:
    """(month, taken_on, active, overdue, due_soon). The month is the one the observation day falls in."""
    day = observation_day(taken_on)
    counts: List[int] = []
    for name, value in (("active", active), ("overdue", overdue), ("due_soon", due_soon)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"kpi_snapshot.{name} must be a non-negative int")
        counts.append(value)
    return day[:7], day, counts[0], counts[1], counts[2]


def profile(company_name: str, vat_number: str, address: str, rsga_name: str,
            technical_director: str) -> Tuple[str, str, str, str, str]:
    """The five profile values, unchanged. Blank is a value; anything but text is rejected."""
    named = {"company_name": company_name, "vat_number": vat_number, "address": address, "rsga_name": rsga_name,
             "technical_director": technical_director}
    for name, value in named.items():
        if not isinstance(value, str):
            raise ValueError(f"save.{name} must be a str")
    return company_name, vat_number, address, rsga_name, technical_director


def messages(value: object) -> List[Tuple[str, str]]:
    """`(role, content)` pairs: a non-blank role and any text, blank included."""
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("messages must be a non-empty list of (role, content) pairs")
    out: List[Tuple[str, str]] = []
    for index, item in enumerate(value):
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise ValueError(f"messages[{index}] must be a (role, content) pair")
        role, content = item
        require_text(f"messages[{index}]", "role", role)
        if not isinstance(content, str):
            raise ValueError(f"messages[{index}].content must be a str")
        out.append((role, content))
    return out


CHANNELS: Tuple[str, ...] = ("email", "sms")
LogEntry = Tuple[str, str, int, str, str]                    # deadline_id, due_date, threshold_days, channel, recipient


def _plain_text(owner: str, name: str, value: object) -> str:
    """Non-blank text that every backend can hold: PostgreSQL `TEXT` has no NUL character."""
    text = require_text(owner, name, value)
    if "\x00" in text:
        raise ValueError(f"{owner}.{name} must not contain a NUL character")
    return text


def channel(owner: str, value: object) -> str:
    if not isinstance(value, str) or value not in CHANNELS:
        raise ValueError(f"{owner}.channel must be one of {', '.join(CHANNELS)}")
    return value


def recipient(kind: object, address: object) -> Tuple[str, str]:
    return channel("add", kind), _plain_text("add", "address", address)


def log_key(owner: str, deadline_id: object, due_date: object, threshold_days: object, kind: object,
            address: object) -> LogEntry:
    """The key of one alert to one recipient. A negative threshold means overdue."""
    if isinstance(threshold_days, bool) or not isinstance(threshold_days, int):
        raise ValueError(f"{owner}.threshold_days must be an int")
    return (_plain_text(owner, "deadline_id", deadline_id), _plain_text(owner, "due_date", due_date), threshold_days,
            channel(owner, kind), _plain_text(owner, "recipient", address))


def log_outcome(status: object, error: object) -> Tuple[str, Optional[str]]:
    checked = _plain_text("record", "status", status)
    if error is None:
        return checked, None
    if not isinstance(error, str) or "\x00" in error:
        raise ValueError("record.error must be a str without NUL characters, or None")
    return checked, error


#: Stored with a delivery whose claim never reported back, in the outbox and in the alert log.
ABANDONED_CLAIM = "claim abandoned: the message may or may not have been sent"


def alert_keys(owner: str, value: object) -> List[LogEntry]:
    """The keys, each once and in the order every backend locks them in. One bad key rejects the whole input."""
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{owner}.keys must be a list of AlertKey")
    out: Dict[LogEntry, None] = {}
    for key in value:
        if not isinstance(key, AlertKey):
            raise ValueError(f"{owner}.keys must hold only AlertKey")
        out[log_key(owner, key.deadline_id, key.due_date, key.threshold_days, key.channel, key.recipient)] = None
    return sorted(out)


def claim_timeout(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("claim.stale_after_seconds must be a positive integer")
    return value


def delivery_outcome(state: object, error: object) -> Tuple[str, Optional[str]]:
    """What a send attempt may report: `sent` or `failed`, nothing else."""
    if not isinstance(state, DeliveryState) or state not in (DeliveryState.SENT, DeliveryState.FAILED):
        raise ValueError("finish.state must be DeliveryState.SENT or DeliveryState.FAILED")
    return log_outcome(state.value, error)


def pages(value: object) -> List[PageRow]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or not value:
        raise ValueError("pages must be a non-empty list of page mappings")
    out: List[PageRow] = []
    seen: set[int] = set()
    for index, page in enumerate(value):
        if not isinstance(page, Mapping) or not all(isinstance(k, str) for k in page):
            raise ValueError(f"pages[{index}] must be a mapping with str keys")
        text = page.get("text")
        if not isinstance(text, str):
            raise ValueError(f"pages[{index}].text must be a str")
        number = page.get("page_number")
        if isinstance(number, bool) or not isinstance(number, int):
            raise ValueError(f"pages[{index}].page_number must be an int")
        if number in seen:
            raise ValueError(f"pages[{index}].page_number {number} is a duplicate")
        seen.add(number)
        extra: Dict[str, Any] = {k: v for k, v in page.items() if k not in _PAGE_KEYS}
        for key, item in extra.items():
            try:
                json.dumps(item, allow_nan=False)
            except (TypeError, ValueError):
                raise ValueError(f"pages[{index}].{key} is not JSON-serialisable") from None
        out.append((index, number, text, json.dumps(extra, allow_nan=False)))
    return out


def vector(owner: str, value: object) -> Tuple[int, str]:
    """(dimension, `[x,y,...]` text) of one embedding. Cosine distance needs finite numbers that are not all zero."""
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError(f"{owner} must be a non-empty list of numbers")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item):
            raise ValueError(f"{owner} must contain only finite numbers")
    if not any(value):
        raise ValueError(f"{owner} must not be all zeros")
    return len(value), "[" + ",".join(repr(float(item)) for item in value) + "]"


def chunks(value: object, embeddings: object) -> Tuple[int, List[ChunkRow]]:
    """(dimension, rows) of the chunks and their vectors; `(0, [])` when both are empty. `chunk_index` is the position of
    a chunk among those of its document, in the order given. A chunk without a document id is never stamped."""
    if not isinstance(value, (list, tuple)) or not isinstance(embeddings, (list, tuple)):
        raise ValueError("chunks and embeddings must be lists")
    if len(value) != len(embeddings):
        raise ValueError("Number of chunks and embeddings must match exactly.")
    out: List[ChunkRow] = []
    positions: Dict[str, int] = {}
    dimension = 0
    for index, (chunk, embedding) in enumerate(zip(value, embeddings)):
        owner = f"chunks[{index}]"
        if not isinstance(chunk, Mapping):
            raise ValueError(f"{owner} must be a mapping")
        document_id = require_text(owner, "document_id", chunk.get("document_id"))
        page, text = chunk.get("page_number"), chunk.get("text")
        if isinstance(page, bool) or not isinstance(page, int):
            raise ValueError(f"{owner}.page_number must be an int")
        if not isinstance(text, str) or not text:
            raise ValueError(f"{owner}.text must be a non-empty str")
        size, literal = vector(f"embeddings[{index}]", embedding)
        if dimension and size != dimension:
            raise ValueError(f"embeddings[{index}] has {size} dimensions, the ones before it have {dimension}")
        dimension = size
        position = positions.get(document_id, 0)
        positions[document_id] = position + 1
        out.append((document_id, position, page, text.encode("utf-8"), literal))
    return dimension, out


def chunk_key(owner: str, value: object) -> Tuple[str, int]:
    """`(document_id, chunk_index)`: a non-blank upload id and a position from 0."""
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError(f"{owner} must be a (document_id, chunk_index) pair")
    document_id, position = value
    if not isinstance(document_id, str) or not document_id.strip():
        raise ValueError(f"{owner} needs a non-empty document_id")
    if isinstance(position, bool) or not isinstance(position, int) or position < 0:
        raise ValueError(f"{owner} needs a chunk_index that is a whole number from 0")
    return document_id, position


def chunk_keys(owner: str, values: object) -> List[Tuple[str, int]]:
    """The pairs of `chunk_key`, at most `MAX_LIST_LIMIT` of them."""
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError(f"{owner} must be an iterable of (document_id, chunk_index) pairs")
    out = [chunk_key(f"{owner}[{index}]", item) for index, item in enumerate(values)]
    if len(out) > MAX_LIST_LIMIT:
        raise ValueError(f"{owner} holds at most {MAX_LIST_LIMIT} keys")
    return out


def records(document_id: str, result: ExtractionResult) -> List[RecordRow]:
    """Every record must already carry the upload id; it is never stamped here."""
    out: List[RecordRow] = []
    for index, record in enumerate(result.records):
        if not isinstance(record, Record):
            raise ValueError(f"records[{index}] must be a Record")
        if record.source_document_id is None:
            raise ValueError(f"records[{index}].source_document_id is missing: stamp the upload id before saving")
        if record.source_document_id != document_id:
            raise ValueError(f"records[{index}].source_document_id does not match document_id {document_id!r}")
        payload = dumps(f"records[{index}]", record.to_dict())
        out.append((str(uuid.uuid4()), index, record.record_key, record.source_page, payload))
    return out


def result_head(result: ExtractionResult) -> Tuple[Optional[str], Optional[str]]:
    """(errors_json, processed_json) of a result."""
    errors = None if result.errors is None else dumps("errors", dict(result.errors))
    processed = None if result.processed_documents is None else dumps(
        "processed_documents", list(result.processed_documents))
    return errors, processed


EditRow = Tuple[ReviewEdit, Optional[str], str]                       # edit, old_json, new_json


@dataclass(frozen=True)
class PreparedResult:
    """One validated result, as the rows to store."""

    document_id: str
    schema: str
    module_id: Optional[str]
    errors: Optional[str]
    processed: Optional[str]
    records: List[RecordRow]


@dataclass(frozen=True)
class PreparedWrite:
    result: PreparedResult
    expected: Optional[str]                  # `snapshot` of what the caller read
    edits: List[EditRow]


def extraction_result(owner: str, document_id: str, result: object) -> PreparedResult:
    require_text(owner, "document_id", document_id)
    if not isinstance(result, ExtractionResult):
        raise ValueError("result must be an ExtractionResult")
    schema = require_text(owner, "schema", result.schema)
    prepared = records(document_id, result)
    errors, processed = result_head(result)
    return PreparedResult(document_id, schema, result.module_id, errors, processed, prepared)


def snapshot(result: Optional[ExtractionResult]) -> Optional[str]:
    """Canonical text of a stored result, to compare what a caller read with what is there now; `None` = nothing."""
    return None if result is None else json.dumps(result.to_dict(), sort_keys=True)


def result_writes(writes: object, reviewer_id: object) -> List[PreparedWrite]:
    if not isinstance(writes, (list, tuple)) or not writes:
        raise ValueError("writes must be a non-empty list of ResultWrite")
    out: List[PreparedWrite] = []
    seen: set[Tuple[str, str]] = set()
    for index, write in enumerate(writes):
        if not isinstance(write, ResultWrite):
            raise ValueError(f"writes[{index}] must be a ResultWrite")
        prepared = extraction_result(f"writes[{index}]", write.document_id, write.result)
        key = (prepared.document_id, prepared.schema)
        if key in seen:
            raise ValueError(f"writes[{index}] repeats a (document, schema) of an earlier write")
        seen.add(key)
        if write.expected is not None and not isinstance(write.expected, ExtractionResult):
            raise ValueError(f"writes[{index}].expected must be an ExtractionResult or None")
        edits = review_edits(write.edits) if write.edits else []
        if edits:
            require_text(f"writes[{index}]", "reviewer_id", reviewer_id)
        for edit, _, _ in edits:
            if edit.schema_name != prepared.schema or edit.module_id not in (None, prepared.module_id):
                raise ValueError(f"writes[{index}] has an edit of another schema or module than its result")
        out.append(PreparedWrite(prepared, snapshot(write.expected), edits))
    return out


def _opt_text(owner: str, name: str, value: object) -> Optional[str]:
    return None if value is None else require_text(owner, name, value)


def _field_value(owner: str, value: FieldValue) -> str:
    return dumps(owner, value.to_dict())


def review_edit(index: int, edit: object) -> Tuple[ReviewEdit, Optional[str], str]:
    """(edit, old_json, new_json) of one audit entry."""
    owner = f"edits[{index}]"
    if not isinstance(edit, ReviewEdit):
        raise ValueError(f"{owner} must be a ReviewEdit")
    require_text(owner, "schema_name", edit.schema_name)
    require_text(owner, "field_name", edit.field_name)
    _opt_text(owner, "module_id", edit.module_id)
    _opt_text(owner, "record_key", edit.record_key)
    _opt_text(owner, "reason", edit.reason)
    page = edit.source_page
    if page is not None and (isinstance(page, bool) or not isinstance(page, int)):
        raise ValueError(f"{owner}.source_page must be an int or None")
    if not isinstance(edit.new_value, FieldValue):
        raise ValueError(f"{owner}.new_value must be a FieldValue")
    if edit.old_value is not None and not isinstance(edit.old_value, FieldValue):
        raise ValueError(f"{owner}.old_value must be a FieldValue or None")
    if edit.old_value == edit.new_value:
        raise ValueError(f"{owner} is unchanged (old_value equals new_value): nothing to audit")
    old_json = None if edit.old_value is None else _field_value(f"{owner}.old_value", edit.old_value)
    return edit, old_json, _field_value(f"{owner}.new_value", edit.new_value)


def review_edits(edits: object) -> List[Tuple[ReviewEdit, Optional[str], str]]:
    if isinstance(edits, (str, bytes)) or not isinstance(edits, (list, tuple)) or not edits:
        raise ValueError("edits must be a non-empty list of ReviewEdit")
    return [review_edit(i, e) for i, e in enumerate(edits)]


def iso_date(owner: str, value: object) -> str:
    """Exactly `YYYY-MM-DD` and a real calendar date (`fromisoformat` alone also accepts other shapes)."""
    if isinstance(value, str) and len(value) == 10:
        try:
            if date.fromisoformat(value).isoformat() == value:
                return value
        except ValueError:
            pass
    raise ValueError(f"{owner}.due_date must be an ISO date YYYY-MM-DD")


def thresholds(owner: str, value: object) -> List[int]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{owner}.thresholds must be a list of non-negative ints")
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(f"{owner}.thresholds must be a list of non-negative ints")
    return list(value)


def scope_ids(owner: str, name: str, values: object) -> List[str]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Iterable):
        raise ValueError(f"{owner}.{name} must be an iterable of non-empty strings")
    out = list(values)
    for item in out:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{owner}.{name} must contain only non-empty strings")
    return out


def expected_results(expected: object) -> Dict[str, Dict[str, Optional[str]]]:
    """upload id -> schema -> `snapshot` of the result the caller read."""
    if not isinstance(expected, Mapping):
        raise ValueError("sync_documents.expected must be a mapping of document id to results")
    out: Dict[str, Dict[str, Optional[str]]] = {}
    for document_id, by_schema in expected.items():
        require_text("sync_documents", "document_id", document_id)
        if not isinstance(by_schema, Mapping):
            raise ValueError("sync_documents.expected values must be mappings of schema to result")
        texts = {}
        for schema, result in by_schema.items():
            require_text("sync_documents", "schema", schema)
            if not isinstance(result, ExtractionResult):
                raise ValueError("sync_documents.expected holds a value that is not an ExtractionResult")
            texts[schema] = snapshot(result)
        out[document_id] = texts
    return out


def deadline_writes(writes: object, scope: Mapping[str, object]) -> List[Tuple[DeadlineWrite, str]]:
    """(write, thresholds JSON) of every deadline; each must belong to an upload of the scope."""
    if not isinstance(writes, (list, tuple)):
        raise ValueError("sync_documents.deadlines must be a list of DeadlineWrite")
    out: List[Tuple[DeadlineWrite, str]] = []
    for index, item in enumerate(writes):
        if not isinstance(item, DeadlineWrite):
            raise ValueError(f"sync_documents.deadlines[{index}] must be a DeadlineWrite")
        if item.source_document_id not in scope:
            raise ValueError(f"sync_documents.deadlines[{index}] belongs to an upload outside `expected`")
        limits = deadline(item.deadline_id, item.module_id, item.schema_name, item.field_name, item.description,
                          item.due_date, item.thresholds, item.source_document, item.source_page,
                          item.source_document_id)
        out.append((item, limits))
    return out


def deadline(deadline_id: str, module_id: str, schema_name: str, field_name: str, description: str, due_date: str,
             limits: object, source_document: Optional[str], source_page: Optional[int],
             source_document_id: Optional[str]) -> str:
    """Validate a deadline upsert; returns the thresholds as JSON text."""
    owner = "upsert"
    require_text(owner, "deadline_id", deadline_id)
    require_text(owner, "module_id", module_id)
    require_text(owner, "schema_name", schema_name)
    require_text(owner, "field_name", field_name)
    require_text(owner, "description", description)
    iso_date(owner, due_date)
    checked = thresholds(owner, limits)
    if source_document is not None and not isinstance(source_document, str):
        raise ValueError(f"{owner}.source_document must be a str or None")
    if source_page is not None and (isinstance(source_page, bool) or not isinstance(source_page, int)):
        raise ValueError(f"{owner}.source_page must be an int or None")
    if source_document_id is not None:
        require_text(owner, "source_document_id", source_document_id)
    return json.dumps(checked)
