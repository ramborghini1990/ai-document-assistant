"""Pydantic v2 request and response models.

Requests forbid unknown keys and never coerce (`"3"` is not 3). Responses are built from the frozen service results with
`model_validate(...)` (attribute access, so this module imports nothing from `app`). The field status is spelled out as
a `Literal` and a test pins it to the domain enum: a new status is an architecture change, not an API change.
"""
from __future__ import annotations

from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple, Union

from pydantic import (BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_validator,
                      model_validator)

FieldStatusName = Literal["EXTRACTED", "EDITED", "CALCULATED", "UNCERTAIN", "MISSING"]
Scalar = Union[str, int, float, None]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=256)]


def _enum_value(value: Any) -> Any:
    return getattr(value, "value", value)


class RequestModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResponseModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True, frozen=True)


class ScopedRequest(RequestModel):
    """The workspace of a call: explicit ids, at least one. An empty list is a 422, never "everything"."""

    document_ids: List[Name] = Field(min_length=1, max_length=500)

    @field_validator("document_ids")
    @classmethod
    def _unique(cls, ids: List[str]) -> List[str]:
        return list(dict.fromkeys(ids))                    # same id twice is the same document, order kept


class RouteRef(BaseModel):
    """A (module, schema) route. Used in requests and responses; validated against the registry by the services."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    module_id: Name
    schema_name: Name

    @classmethod
    def of(cls, route: Tuple[str, str]) -> "RouteRef":
        return cls(module_id=route[0], schema_name=route[1])

    def as_tuple(self) -> Tuple[str, str]:
        return (self.module_id, self.schema_name)


# ----------------------------------------------------------------------------- health, catalog
class HealthOut(ResponseModel):
    status: Literal["ok"] = "ok"


class ReadyOut(ResponseModel):
    status: Literal["ready", "not_ready"]
    database: bool
    modules: int
    schemas: int


class CatalogField(ResponseModel):
    name: str
    type: str
    label: str
    description: str
    required: bool


def _values(value: Any) -> Any:
    """The registry keeps schemas and fields in dicts keyed by name; the API lists them in registry order."""
    return list(value.values()) if isinstance(value, dict) else value


class CatalogSchema(ResponseModel):
    name: str
    label: str
    description: str
    fields: Annotated[List[CatalogField], BeforeValidator(_values)]


class CatalogModule(ResponseModel):
    module_id: str
    label: str
    version: str
    schemas: Annotated[List[CatalogSchema], BeforeValidator(_values)]


class RouteOptionOut(ResponseModel):
    module_id: str
    schema_name: str
    label: str


# ----------------------------------------------------------------------------- documents, routing
class DocumentOut(ResponseModel):
    document_id: str
    name: str = Field(validation_alias="filename")
    uploaded_at: str


class DocumentDetailOut(ResponseModel):
    document_id: str
    name: str
    chunks: int
    pages: int
    status: str


class IngestOut(ResponseModel):
    document_id: str
    name: str
    chunks: int
    pages: int


class RoutingPlanIn(ScopedRequest):
    preferred_module: Optional[Name] = None


class RoutingDecisionOut(BaseModel):
    document_id: str
    document: str
    route: Optional[RouteRef]
    score: float
    runner_up: Optional[RouteRef]
    reason: str


class RoutingPlanOut(BaseModel):
    decisions: List[RoutingDecisionOut]


# ----------------------------------------------------------------------------- extraction
class ManualExtractionIn(ScopedRequest):
    module_id: Name
    schema_name: Name


class PipelineExtractionIn(ScopedRequest):
    """`routes`: document id -> route, or null to exclude it (the automatic plan is `POST /v1/routing/plan`).
    `routed_to`: the mapping returned by the previous pipeline run (session bookkeeping owned by the caller)."""

    routes: Dict[Name, Optional[RouteRef]]
    routed_to: Dict[Name, RouteRef] = Field(default_factory=dict)


class ExtractionOut(BaseModel):
    n_tasks: int
    total_records: int
    errors: Dict[str, str]
    changed_routes: List[RouteRef]
    routed_to: Dict[str, RouteRef]

    @classmethod
    def of(cls, outcome: Any) -> "ExtractionOut":
        """From a service `ExtractionOutcome` (attribute access only: this module imports nothing from `app`)."""
        return cls(
            n_tasks=outcome.n_tasks, total_records=outcome.total_records, errors=dict(outcome.errors),
            changed_routes=[RouteRef.of(r) for r in outcome.changed_routes],
            routed_to={document_id: RouteRef.of(r) for document_id, r in outcome.routed_to.items()})


# ----------------------------------------------------------------------------- background jobs (ADR 0003)
JobStatusName = Literal["queued", "running", "succeeded", "failed"]
JobKindName = Literal["ingest_document", "extract_manual", "extract_pipeline"]


class JobProgressOut(BaseModel):
    """`done / total` as reported by the running service (documents for an extraction; a 0-100 scale for an ingestion).
    `0 / 0` until the job reports something."""

    done: int
    total: int


class JobErrorOut(BaseModel):
    """A failed job's reason. `code` is the same string the synchronous endpoints use in their error envelope;
    `internal_error` carries a generic message (the detail is in the server log only)."""

    code: str
    message: str


class JobOut(BaseModel):
    """One job. Poll `GET /v1/jobs/{job_id}` until `status` is `succeeded` or `failed`. A successful ingestion fills
    `ingestion`; a successful extraction fills `extraction` (its `routed_to` is the mapping to send with the next pipeline
    run). A failed job fills `error`. A job that fails is still a 200: the failure is the job's state."""

    job_id: str
    kind: JobKindName
    status: JobStatusName
    requested_by: str
    created_at: str
    started_at: Optional[str]
    finished_at: Optional[str]
    progress: JobProgressOut
    ingestion: Optional[IngestOut]
    extraction: Optional[ExtractionOut]
    error: Optional[JobErrorOut]

    @classmethod
    def of(cls, view: Any) -> "JobOut":
        """From a service `JobView` (attribute access only)."""
        job = view.job
        error = None if job.error_code is None else JobErrorOut(
            code=job.error_code, message=job.error_message or job.error_code)
        return cls(
            job_id=job.job_id, kind=job.kind, status=_enum_value(job.status), requested_by=job.requested_by,
            created_at=job.created_at, started_at=job.started_at, finished_at=job.finished_at,
            progress=JobProgressOut(done=job.progress_done, total=job.progress_total),
            ingestion=None if view.ingestion is None else IngestOut.model_validate(view.ingestion),
            extraction=None if view.extraction is None else ExtractionOut.of(view.extraction),
            error=error)


# ----------------------------------------------------------------------------- review
class FieldValueOut(ResponseModel):
    raw_value: Optional[str]
    normalized_value: Scalar
    status: Annotated[FieldStatusName, BeforeValidator(_enum_value)]


class ReviewGridIn(ScopedRequest):
    module_id: Name
    schema_name: Name


class ReviewChildGridOut(BaseModel):
    """The grid of one child set (ADR 0016): `_rid` is the `_rid` of the record row it belongs to, `_cid` the child's key."""

    columns: List[str]
    rows: List[Dict[str, str]]


class ReviewGridOut(BaseModel):
    """`version` fingerprints the stored records (children included) the rows were built from; send it back unchanged
    on `PUT /v1/review`. `children` maps each child set of the schema to its grid; `{}` for a schema without any."""

    version: str
    columns: List[str]
    rows: List[Dict[str, str]]
    children: Dict[str, ReviewChildGridOut] = Field(default_factory=dict)


class ReviewSaveIn(ReviewGridIn):
    """Rows exactly as `ReviewGridOut` returned them (cells are display text), with its `version`. A row that carries
    `_rid` must carry every column; a row without `_rid` is a new one and names a workspace document in
    `source_document`. A `version` that no longer matches the stored records is a 409 and nothing is written.

    `children` (optional) maps a child set to its edited rows, as `ReviewGridOut.children` returned them: a row that
    carries `_cid` must carry every column, a row without `_cid` is a new child of the record named by its `_rid`, and
    a child whose row is missing is removed. A child set that is not listed keeps its stored children."""

    version: Name
    rows: List[Dict[str, Optional[str]]]
    children: Optional[Dict[Name, List[Dict[str, Optional[str]]]]] = None


class ReviewOutcomeOut(ResponseModel):
    changed: bool
    saved_documents: int
    events: int


class AuditEventOut(ResponseModel):
    event_id: str
    document_id: str
    module_id: Optional[str]
    schema_name: str
    field_name: str
    record_key: Optional[str]
    source_page: Optional[int]
    reason: Optional[str]
    reviewer_id: str
    reviewed_at: str
    old_value: Optional[FieldValueOut]
    new_value: FieldValueOut


# ----------------------------------------------------------------------------- reports
ReportFormat = Literal["xlsx", "docx"]


class ModuleReportIn(ScopedRequest):
    """`selected_fields`: schema -> field names to include (a schema left out, or an empty list, means all)."""

    selected_fields: Dict[Name, List[Name]] = Field(default_factory=dict)


class PlatformReportIn(ScopedRequest):
    preferred_module: Name
    routes: Dict[Name, Optional[RouteRef]] = Field(default_factory=dict)
    selected_fields: Dict[Name, Dict[Name, List[Name]]] = Field(default_factory=dict)


# ----------------------------------------------------------------------------- deadlines, dashboard
class DeadlineSyncIn(ScopedRequest):
    pass


class DeadlineSyncOut(BaseModel):
    live_deadlines: int


class DeadlinesClearedOut(BaseModel):
    deactivated: int


class DeadlineOut(ResponseModel):
    deadline_id: str
    module_id: str
    schema_name: str
    field_name: str
    description: str
    due_date: str
    thresholds: List[int]
    active: bool
    created_at: str
    source_document: Optional[str]
    source_page: Optional[int]
    source_document_id: Optional[str]


class KpisOut(BaseModel):
    active: int
    overdue: int
    due_soon: int
    deadlines: List[DeadlineOut]


# ----------------------------------------------------------------------------- alerts
class RecipientIn(RequestModel):
    channel: str
    address: str


class RecipientOut(BaseModel):
    id: str
    channel: str
    address: str


class RecipientsClearedOut(BaseModel):
    deactivated: int


class ChannelStatusOut(ResponseModel):
    name: str
    configured: bool
    missing_settings: List[str]


class ReadinessOut(ResponseModel):
    can_send: bool
    blockers: List[str]
    warnings: List[str]
    n_deadlines: int
    n_alerts: int
    n_email: int
    n_sms: int
    email_configured: bool
    sms_configured: bool
    pending: int


class DispatchOut(ResponseModel):
    stats: Dict[str, int]
    errors: List[str]
    dry_run: bool


# ----------------------------------------------------------------------------- chat, profile
class ConversationOut(BaseModel):
    conversation_id: str


class AskIn(ScopedRequest):
    conversation_id: Name
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class AnswerOut(BaseModel):
    answer: str


class MessageOut(BaseModel):
    id: str
    role: str
    content: str
    created_at: Optional[str] = None


class ProfileIn(RequestModel):
    company_name: Annotated[str, StringConstraints(max_length=256)]
    vat_number: Annotated[str, StringConstraints(max_length=64)] = ""
    address: Annotated[str, StringConstraints(max_length=512)] = ""
    rsga_name: Annotated[str, StringConstraints(max_length=256)] = ""
    technical_director: Annotated[str, StringConstraints(max_length=256)] = ""


class ProfileOut(BaseModel):
    company_name: str
    vat_number: str
    address: str
    rsga_name: str
    technical_director: str


# ----------------------------------------------------------------------------- personal data (ADR 0020)
MIN_SEARCH_CHARS = 3        # equals `app.services.privacy.MIN_SEARCH_CHARS` (a test pins it): this module imports no app


def _channel_matches_the_kind(kind: str, channel: Optional[str]) -> None:
    if (kind == "recipient") != (channel is not None):
        raise ValueError("channel is required for a recipient and not allowed for any other kind")


class PrivacyExportIn(RequestModel):
    """One subject, named exactly: a user id, a recipient (with its channel) or a text to look for in the given
    documents. Nothing is inferred from the subject text."""

    kind: Literal["user", "recipient", "text"]
    subject: Name
    channel: Optional[Literal["email", "sms"]] = None
    document_ids: Optional[List[Name]] = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _shape(self) -> "PrivacyExportIn":
        _channel_matches_the_kind(self.kind, self.channel)
        if (self.kind == "text") != (self.document_ids is not None):
            raise ValueError("document_ids is required for a text search and not allowed for any other kind")
        if self.kind == "text" and len(self.subject) < MIN_SEARCH_CHARS:
            raise ValueError(f"a text search needs at least {MIN_SEARCH_CHARS} characters")
        return self


class PrivacyErasureIn(RequestModel):
    kind: Literal["user", "recipient"]
    subject: Name
    channel: Optional[Literal["email", "sms"]] = None

    @model_validator(mode="after")
    def _shape(self) -> "PrivacyErasureIn":
        _channel_matches_the_kind(self.kind, self.channel)
        return self


class CandidateOut(ResponseModel):
    source: str
    document_id: Optional[str]
    location: str
    matches: int


class PersonalDataExportOut(ResponseModel):
    kind: str
    generated_at: str
    sections: Dict[str, List[Dict[str, Any]]]
    candidates: List[CandidateOut]


class ErasureReceiptOut(ResponseModel):
    kind: str
    alias: str
    ledger_id: str
    erased_at: str
    counts: Dict[str, int]
    retained: List[str]
    notice: str
