"""Repository Protocols (ADR 0001, Prep Step 4) and the small value types they exchange.

Rules shared by every method:
- `tenant_id` is a keyword argument. `None` means the configured default tenant; a blank value raises
  `ValueError`. A row of another tenant is indistinguishable from a missing row.
- Documents are identified by `document_id`; `filename` is a display name only and is never a lookup key.
- Repositories store and return. They never compute, recalculate or repair a value.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from app.domain.jobs import JobStatus
from app.domain.models import ExtractionResult, FieldValue


# ----------------------------------------------------------------------------- users
class UserDirectory(Protocol):
    """The ids that may own documents. Not a sixth data repository: it holds opaque ids only, until SSO / RBAC.

    PostgreSQL scopes users per tenant. The legacy SQLite `users` table has no tenant column yet (ADR 0004): there the
    tenant is validated and ignored."""

    def create(self, *, tenant_id: Optional[str] = None) -> str:
        """Register a new anonymous user (uuid4) and return its id."""
        ...

    def ensure(self, user_id: str, *, tenant_id: Optional[str] = None) -> None:
        """Register a caller-supplied id; a no-op when it exists. `ValueError` for a blank id (never defaulted)."""
        ...


# ----------------------------------------------------------------------------- documents
@dataclass(frozen=True)
class StoredDocument:
    """One uploaded document. `document_id` is its identity; `filename` is for display."""

    document_id: str
    tenant_id: str
    user_id: str
    filename: str
    uploaded_at: str
    removed_at: Optional[str] = None


class DocumentRepository(Protocol):
    def add(self, user_id: str, filename: str, *, document_id: Optional[str] = None,
            tenant_id: Optional[str] = None) -> StoredDocument:
        """Register an upload. A fresh uuid4 is made when `document_id` is not given.

        Raises `DocumentIdConflict` when the id exists (for any tenant) and `NotFound` for an unknown user.
        """
        ...

    def get(self, document_id: str, *, tenant_id: Optional[str] = None,
            include_removed: bool = False) -> Optional[StoredDocument]: ...

    def list_documents(self, *, tenant_id: Optional[str] = None,
                       include_removed: bool = False) -> List[StoredDocument]: ...

    def mark_removed(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        """Soft-delete the document row and hard-delete its page text and extraction records.

        Review events are kept (audit trail). Idempotent. Raises `NotFound` for an unknown document.
        Deactivating its deadlines is the caller's duty (`DeadlineRepository.deactivate_for_document`).
        """
        ...

    def save_pages(self, document_id: str, pages: Sequence[Mapping[str, Any]], *,
                   tenant_id: Optional[str] = None) -> None:
        """Replace the persisted page text of a document (same dict shape as `DocumentRef.pages`)."""
        ...

    def get_pages(self, document_id: str, *, tenant_id: Optional[str] = None) -> Tuple[Mapping[str, Any], ...]: ...


# ----------------------------------------------------------------------------- extraction results
class ExtractionRepository(Protocol):
    """Stores one `ExtractionResult` per (tenant, document, schema), exactly as given.

    Saving replaces the previous set atomically. Nothing is recomputed on the way in or out: a status is
    never changed and a derivation never overwrites `EXTRACTED` / `EDITED`. Merging with earlier results
    (`merge_result`) is the caller's job.
    """

    def save_result(self, document_id: str, result: ExtractionResult, *,
                    tenant_id: Optional[str] = None) -> None:
        """Every record must carry `source_document_id == document_id` (never guessed or stamped here).

        Raises `ValueError` for a bad record and `NotFound` for an unknown or removed document.
        """
        ...

    def load_result(self, document_id: str, schema: str, *,
                    tenant_id: Optional[str] = None) -> Optional[ExtractionResult]:
        """`None` when nothing was saved. A corrupt row raises `ValueError` naming the offending key."""
        ...

    def list_schemas(self, document_id: str, *, tenant_id: Optional[str] = None) -> List[str]: ...

    def delete_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        """Delete every stored result of the document; returns how many (schemas) were deleted."""
        ...


# ----------------------------------------------------------------------------- review audit trail
@dataclass(frozen=True)
class ReviewEdit:
    """One field change made by a human reviewer. `old_value` is `None` for a field that had no value row."""

    schema_name: str
    field_name: str
    new_value: FieldValue
    old_value: Optional[FieldValue] = None
    module_id: Optional[str] = None
    record_key: Optional[str] = None
    source_page: Optional[int] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class ReviewEvent:
    """A persisted edit: who changed what, from which value, to which value, and when (UTC)."""

    event_id: str
    tenant_id: str
    document_id: str
    schema_name: str
    field_name: str
    new_value: FieldValue
    old_value: Optional[FieldValue]
    reviewer_id: str
    reviewed_at: str
    module_id: Optional[str] = None
    record_key: Optional[str] = None
    source_page: Optional[int] = None
    reason: Optional[str] = None


class ReviewRepository(Protocol):
    """Append-only audit trail (ISO 14001). There is deliberately no update or delete operation: the table
    also rejects them at database level, and events outlive the removal of their document."""

    def record_edits(self, document_id: str, edits: Sequence[ReviewEdit], *, reviewer_id: str,
                     tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        """Append the edits in one transaction, all with the same reviewer and UTC timestamp.

        `reviewer_id` is required and never defaulted (no auth yet: the caller supplies it). Raises
        `ValueError` for a malformed edit (nothing is written) and `NotFound` for an unknown or removed document.
        """
        ...

    def list_events(self, document_id: str, *, schema_name: Optional[str] = None,
                    record_key: Optional[str] = None, tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        """Oldest first. Also works for a removed document."""
        ...


# ----------------------------------------------------------------------------- deadlines
@dataclass(frozen=True)
class StoredDeadline:
    """A deadline row. `deadline_id` is deterministic (see `app/alerts/deadlines.py`); `due_date` is ISO."""

    deadline_id: str
    tenant_id: str
    module_id: str
    schema_name: str
    field_name: str
    description: str
    due_date: str
    thresholds: Tuple[int, ...]
    active: bool
    created_at: str
    source_document: Optional[str] = None
    source_page: Optional[int] = None
    source_document_id: Optional[str] = None


class DeadlineRepository(Protocol):
    """Tenant-scoped counterpart of the deadline functions in `app.alerts.store`, with the same semantics:
    deactivation is a soft delete, `alert_log` is never touched, and an empty id scope means "nothing"."""

    def upsert(self, deadline_id: str, module_id: str, schema_name: str, field_name: str, description: str,
               due_date: str, thresholds: Sequence[int], *, source_document: Optional[str] = None,
               source_page: Optional[int] = None, source_document_id: Optional[str] = None,
               tenant_id: Optional[str] = None) -> None:
        """Insert or update (due date, description, thresholds; reactivates). The id is the primary key:
        an id owned by another tenant raises `DeadlineIdConflict` and that row is left untouched."""
        ...

    def list_active(self, *, tenant_id: Optional[str] = None) -> List[StoredDeadline]:
        """Active deadlines of the tenant, soonest due date first."""
        ...

    def deactivate_for_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        """Deactivate the deadlines of one upload, by id only (never by file name). Returns the count."""
        ...

    def deactivate_missing(self, keep_ids: Iterable[str], document_ids: Iterable[str], *,
                           tenant_id: Optional[str] = None) -> int:
        """Deactivate the active deadlines of these uploads that are not in `keep_ids`. An empty
        `document_ids` deactivates nothing."""
        ...

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int:
        """Tenant-scoped replacement of the global `deactivate_all_deadlines`."""
        ...

    def count_active_other_tenants(self, *, tenant_id: Optional[str] = None) -> int:
        """How many active deadlines this tenant does not see (other tenants', and legacy rows with none).

        The one deliberate cross-tenant answer: a number and nothing else, so that a dispatch limited to one tenant
        can report what it skips (ADR 0004)."""
        ...


# ----------------------------------------------------------------------------- background jobs (ADR 0003)
@dataclass(frozen=True)
class StoredJob:
    """One background job. `kind` is an opaque string here (the service validates it); timestamps are UTC ISO strings.

    `params` and `result` are JSON objects exactly as stored: no upload bytes ever, only ids, names and settings.
    `progress_done / progress_total` come from the callbacks of the service that runs the job."""

    job_id: str
    tenant_id: str
    kind: str
    status: JobStatus
    requested_by: str
    params: Mapping[str, Any]
    created_at: str
    progress_done: int = 0
    progress_total: int = 0
    result: Optional[Mapping[str, Any]] = None
    error_code: Optional[str] = None
    error_message: Optional[str] = None
    started_at: Optional[str] = None
    heartbeat_at: Optional[str] = None
    finished_at: Optional[str] = None


class JobRepository(Protocol):
    """Durable job state. Every transition is one conditional statement, so concurrent workers and duplicate
    deliveries cannot both win: a method that does not apply (wrong status, unknown id, other tenant) returns `False`
    and changes nothing. A terminal job (`succeeded` / `failed`) never changes again."""

    def create(self, kind: str, requested_by: str, params: Mapping[str, Any], *,
               tenant_id: Optional[str] = None) -> StoredJob:
        """A new `queued` job with a fresh uuid4. `ValueError` for a blank kind or requester or non-JSON params."""
        ...

    def get(self, job_id: str, *, tenant_id: Optional[str] = None) -> Optional[StoredJob]:
        """`None` for an unknown id or a job of another tenant. A corrupt row raises `ValueError` naming the job."""
        ...

    def list_jobs(self, *, limit: int = 50, tenant_id: Optional[str] = None) -> List[StoredJob]:
        """Newest first, at most `limit` (1-1000)."""
        ...

    def claim_running(self, job_id: str, *, tenant_id: Optional[str] = None) -> bool:
        """`queued -> running` (stamps `started_at` and the heartbeat). Only one caller can win."""
        ...

    def update_progress(self, job_id: str, done: int, total: int, *, tenant_id: Optional[str] = None) -> bool:
        """While `running` only, and never backwards (a lower `done` is ignored). Also the heartbeat."""
        ...

    def mark_succeeded(self, job_id: str, result: Mapping[str, Any], *, tenant_id: Optional[str] = None) -> bool:
        """`running -> succeeded` with the JSON result."""
        ...

    def mark_failed(self, job_id: str, error_code: str, error_message: str, *,
                    tenant_id: Optional[str] = None) -> bool:
        """`queued | running -> failed`."""
        ...

    def fail_if_stale(self, job_id: str, *, status: JobStatus, older_than_seconds: int, error_code: str,
                      error_message: str, tenant_id: Optional[str] = None) -> bool:
        """Fail the job when it is still in `status` (`queued` or `running`) and has shown no sign of life for that
        long: `queued` counts from creation, `running` from its last heartbeat. Measured with the repository clock."""
        ...
