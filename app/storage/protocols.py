"""Repository Protocols (ADR 0001, Prep Step 4) and the small value types they exchange.

Rules shared by every method:
- `tenant_id` is a keyword argument. `None` means the configured default tenant; a blank value raises
  `ValueError`. A row of another tenant is indistinguishable from a missing row.
- Documents are identified by `document_id`; `filename` is a display name only and is never a lookup key.
- Repositories store and return. They never compute, recalculate or repair a value.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Protocol, Sequence, Tuple

from app.domain.alerts import AlertKey, DeliveryState, OutboxClaim
from app.domain.jobs import JobStatus
from app.domain.models import ExtractionResult, FieldValue


# ----------------------------------------------------------------------------- vector index (ADR 0008)
@dataclass(frozen=True)
class ChunkMatch:
    """One chunk found by a vector search. `filename` is the document's display name; `distance` is the cosine
    distance (0 = same direction)."""

    document_id: str
    filename: str
    page_number: int
    chunk_index: int
    text: str
    distance: float


@dataclass(frozen=True)
class ChunkText:
    """One chunk as the lexical side of a hybrid search reads it (ADR 0017): its text and where it sits, without a vector
    and without a distance."""

    document_id: str
    filename: str
    page_number: int
    chunk_index: int
    text: str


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


# ----------------------------------------------------------------------------- company profile (ADR 0007)
@dataclass(frozen=True)
class StoredProfile:
    """The company data of one tenant (report headers and signatures). Rows copied from the old installation-wide
    table may hold `None` where nothing was ever written."""

    tenant_id: str
    company_name: str
    vat_number: Optional[str]
    address: Optional[str]
    rsga_name: Optional[str]
    technical_director: Optional[str]
    updated_at: Optional[str]


class ProfileRepository(Protocol):
    def get(self, *, tenant_id: Optional[str] = None) -> Optional[StoredProfile]:
        """`None` when this tenant never saved a profile."""
        ...

    def save(self, company_name: str, vat_number: str = "", address: str = "", rsga_name: str = "",
             technical_director: str = "", *, tenant_id: Optional[str] = None) -> StoredProfile:
        """Insert or replace the tenant's profile with the values exactly as given (blank is allowed). `ValueError`
        for a value that is not text."""
        ...


# ----------------------------------------------------------------------------- conversations (ADR 0007)
@dataclass(frozen=True)
class StoredConversation:
    """One chat conversation of a user. `document_id` is only set on rows written before ADR 0007."""

    conversation_id: str
    tenant_id: str
    user_id: str
    created_at: Optional[str]
    document_id: Optional[str] = None


@dataclass(frozen=True)
class StoredMessage:
    message_id: str
    tenant_id: str
    conversation_id: str
    role: str
    content: str
    created_at: Optional[str]


class ConversationRepository(Protocol):
    """Conversations and their messages. Messages are only appended; who may read a conversation (its user) is the
    service's rule."""

    def create(self, user_id: str, *, tenant_id: Optional[str] = None) -> StoredConversation:
        """A new empty conversation with a fresh uuid4. `NotFound` for an unknown user."""
        ...

    def get(self, conversation_id: str, *, tenant_id: Optional[str] = None) -> Optional[StoredConversation]: ...

    def add_messages(self, conversation_id: str, messages: Sequence[Tuple[str, str]], *,
                     tenant_id: Optional[str] = None) -> List[StoredMessage]:
        """Append `(role, content)` pairs in one transaction, all with the same timestamp: all or none. `ValueError`
        for a malformed pair (nothing is written) and `NotFound` for an unknown conversation."""
        ...

    def list_messages(self, conversation_id: str, *, tenant_id: Optional[str] = None) -> List[StoredMessage]:
        """In the order they were appended. Empty for an unknown conversation."""
        ...


# ----------------------------------------------------------------------------- alert recipients and log (ADR 0007)
@dataclass(frozen=True)
class StoredRecipient:
    recipient_id: str
    tenant_id: str
    channel: str
    address: str
    active: bool


class RecipientRepository(Protocol):
    """The alert recipients of one tenant. A recipient is `(channel, address)`; removal is a soft delete."""

    def add(self, channel: str, address: str, *, tenant_id: Optional[str] = None) -> StoredRecipient:
        """Insert, or reactivate the same pair keeping its id. `ValueError` for an unknown channel or a blank address."""
        ...

    def list_active(self, channel: Optional[str] = None, *,
                    tenant_id: Optional[str] = None) -> List[StoredRecipient]:
        """In the order they were first added, optionally of one channel."""
        ...

    def deactivate(self, recipient_id: str, *, tenant_id: Optional[str] = None) -> bool:
        """False when the tenant has no active recipient with this id."""
        ...

    def deactivate_all(self, *, tenant_id: Optional[str] = None) -> int: ...


class AlertLogRepository(Protocol):
    """The outcomes of real send attempts of one tenant. Entries are only appended. A `sent` is unique per tenant,
    deadline, due date, threshold, channel and recipient."""

    def was_sent(self, deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str, *,
                 tenant_id: Optional[str] = None) -> bool:
        """True only for a logged `sent`."""
        ...

    def record(self, deadline_id: str, due_date: str, threshold_days: int, channel: str, recipient: str, status: str,
               *, error: Optional[str] = None, tenant_id: Optional[str] = None) -> None:
        """`threshold_days` may be negative (overdue). A second `sent` of the same key raises `AlertAlreadySent`."""
        ...


class AlertOutboxRepository(Protocol):
    """The deliveries of one tenant's alerts, one row per `AlertKey` (ADR 0012). A message is sent only by the holder of
    the claim on its keys. Every outcome is appended to the alert log in the same transaction. Keys are validated like
    those of `AlertLogRepository` (`ValueError`, nothing written)."""

    def enqueue(self, keys: Sequence[AlertKey], *, tenant_id: Optional[str] = None) -> int:
        """Add a `pending` row for each key that has none and no logged `sent`. Returns how many were added."""
        ...

    def unavailable(self, keys: Sequence[AlertKey], *,
                    tenant_id: Optional[str] = None) -> Dict[AlertKey, DeliveryState]:
        """The keys a claim would refuse: `sent`, `sending` or `unknown`. Writes nothing."""
        ...

    def claim(self, keys: Sequence[AlertKey], *, stale_after_seconds: int,
              tenant_id: Optional[str] = None) -> OutboxClaim:
        """In one transaction: every key that is `pending` or `failed` (or has no row yet) and has no logged `sent`
        becomes `sending` under a new token. Of two concurrent callers exactly one gets a key. A `sending` row claimed
        more than `stale_after_seconds` ago becomes `unknown`, is logged and is never claimed again."""
        ...

    def finish(self, token: str, state: DeliveryState, *, error: Optional[str] = None,
               tenant_id: Optional[str] = None) -> int:
        """Record `sent` or `failed` for the rows of one claim and append it to the alert log. A claim that became
        `unknown` meanwhile still takes its real outcome. Returns the number of rows: 0 for a token that holds none."""
        ...


class TenantDirectory(Protocol):
    """Not a repository: it is not scoped to a tenant, and only the scheduled alert run uses it (ADR 0012)."""

    def tenants_with_active_deadlines(self) -> List[str]:
        """The ids of the tenants that have an active deadline, sorted. Ids only; a blank or missing one is skipped."""
        ...


# ----------------------------------------------------------------------------- KPI history (ADR 0014)
@dataclass(frozen=True)
class StoredKpiSnapshot:
    """The deadline figures of one tenant as observed on `taken_on` (ISO date); `month` (`YYYY-MM`) is its month."""

    tenant_id: str
    month: str
    taken_on: str
    active: int
    overdue: int
    due_soon: int


class KpiSnapshotRepository(Protocol):
    """At most one row per tenant and calendar month: the latest observation made in that month. The figures are the
    caller's; nothing is computed or filled in here."""

    def record(self, taken_on: str, *, active: int, overdue: int, due_soon: int,
               tenant_id: Optional[str] = None) -> None:
        """Store the observation as its month's row. One of an earlier day than the stored row changes nothing.
        `ValueError` for a day that is not an ISO date or a figure that is not a count; nothing is written then."""
        ...

    def get(self, month: str, *, tenant_id: Optional[str] = None) -> Optional[StoredKpiSnapshot]:
        """The row of `month` (`YYYY-MM`), `None` when nothing was observed then. `ValueError` for another shape."""
        ...


# ----------------------------------------------------------------------------- model usage (ADR 0021)
class ModelUsageRepository(Protocol):
    """A counter per tenant, calendar month (`period`, `YYYY-MM`) and kind of model operation. The caller says which
    limit applies; the repository only makes "add if it still fits" one atomic step, so concurrent processes can never
    take more than the limit between them. Kinds are opaque strings here."""

    def reserve(self, period: str, kind: str, units: int, *, limit: Optional[int],
                tenant_id: Optional[str] = None) -> bool:
        """Add `units` (at least 1) to the counter when the total stays within `limit` (`None` = no limit), in one
        statement. `False`, with nothing changed, when it would not fit. `ValueError` for a bad period, kind, number of
        units or limit; nothing is written then."""
        ...

    def release(self, period: str, kind: str, units: int, *, tenant_id: Optional[str] = None) -> None:
        """Give `units` (at least 1) back, never below zero. A counter that does not exist stays absent."""
        ...

    def used(self, period: str, kind: str, *, tenant_id: Optional[str] = None) -> int:
        """The counter, `0` when nothing was taken."""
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
        """Soft-delete the document row, hard-delete its page text and extraction records and deactivate its
        deadlines, in one transaction.

        Review events are kept (audit trail). Idempotent. Raises `NotFound` for an unknown document.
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

    def replace_results(self, writes: Sequence[ResultWrite], *, reviewer_id: str = "",
                        tenant_id: Optional[str] = None) -> List[ReviewEvent]:
        """Compare-and-set of several results with their audit events, in one transaction (ADR 0011).

        Each write names in `expected` what the caller read. When one of them is no longer what is stored, raises
        `ResultConflict`; an unknown or removed document raises `NotFound`. In both cases nothing is written, results
        and events alike. `reviewer_id` is required as soon as a write carries edits (`ValueError`), as is a distinct
        (document, schema) per write. Returns the appended events, in the order given.
        """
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


@dataclass(frozen=True)
class ResultWrite:
    """One result of `ExtractionRepository.replace_results`: what to store for (document, `result.schema`), what the
    caller read there (`None` = nothing was stored) and the audit entries of the change."""

    document_id: str
    result: ExtractionResult
    expected: Optional[ExtractionResult]
    edits: Tuple[ReviewEdit, ...] = ()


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


@dataclass(frozen=True)
class DeadlineWrite:
    """One deadline of `DeadlineRepository.sync_documents`: the arguments of `upsert`, with the upload id required."""

    deadline_id: str
    module_id: str
    schema_name: str
    field_name: str
    description: str
    due_date: str
    thresholds: Tuple[int, ...]
    source_document_id: str
    source_document: Optional[str] = None
    source_page: Optional[int] = None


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

    def sync_documents(self, deadlines: Sequence[DeadlineWrite], *,
                       expected: Mapping[str, Mapping[str, ExtractionResult]],
                       tenant_id: Optional[str] = None) -> int:
        """Make the registry of some uploads equal to `deadlines`, in one transaction (ADR 0011): upsert each and
        deactivate every other active deadline of those uploads. Returns how many were deactivated.

        `expected` names the uploads and, for each, the stored extraction results (schema -> result) the deadlines were
        built from. Raises `ResultConflict` when they are no longer what is stored, `NotFound` for an unknown or removed
        upload and `DeadlineIdConflict` like `upsert`; nothing is written then. Every deadline belongs to one of the
        named uploads (`ValueError`). An empty `expected` writes nothing."""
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


# ----------------------------------------------------------------------------- personal data (ADR 0020)
@dataclass(frozen=True)
class Footprint:
    """Everything stored about one subject in one tenant, by source table. A row is a plain mapping of column to stored
    value (no secrets such as claim tokens). An empty footprint means the subject is unknown to the tenant."""

    sections: Mapping[str, Tuple[Mapping[str, Any], ...]]

    def is_empty(self) -> bool:
        return not any(self.sections.values())


@dataclass(frozen=True)
class LedgerEntry:
    """One line of the append-only `erasure_ledger`: who asked, when, the alias that replaced the subject and how many
    rows each step changed. It never holds the erased value."""

    ledger_id: str
    tenant_id: str
    subject_kind: str
    alias: str
    requested_by: str
    erased_at: str
    counts: Mapping[str, int]


class PrivacyRepository(Protocol):
    """Export and erasure of one subject's personal data, inside one tenant (ADR 0020).

    An erasure is one transaction: all of it or nothing. `alias_for` receives the id of the ledger entry about to be
    written and returns the alias that replaces the subject (the service computes it with its key; storage never sees
    the key). `review_events` is never changed: its rows are counted as retained.

    Raises `ValueError` for a blank subject, `NotFound` when the tenant holds nothing about it (another tenant's rows
    do not count) and `ErasureBlocked` while a job of the user is queued or running, or an alert to the recipient is
    being sent. Nothing is changed in the last two cases."""

    def user_footprint(self, user_id: str, *, tenant_id: Optional[str] = None) -> Footprint:
        """Documents, conversations with their messages, review events and jobs of the user, and ledger entries they
        requested."""
        ...

    def recipient_footprint(self, channel: str, address: str, *, tenant_id: Optional[str] = None) -> Footprint:
        """The recipient row, its alert log entries and its delivery outbox rows."""
        ...

    def erase_user(self, user_id: str, *, alias_for: Callable[[str], str], requested_by: str,
                   tenant_id: Optional[str] = None) -> LedgerEntry:
        """Delete the user's conversations and messages; replace the user by the alias on their documents and jobs;
        drop their `users` row when nothing else refers to it; append the ledger entry."""
        ...

    def erase_recipient(self, channel: str, address: str, *, alias_for: Callable[[str], str], requested_by: str,
                        tenant_id: Optional[str] = None) -> LedgerEntry:
        """Delete the recipient and its pending or failed deliveries (they must never be sent); replace the address by
        the alias in the alert log and in the other deliveries; append the ledger entry."""
        ...

    def list_ledger(self, *, tenant_id: Optional[str] = None) -> List[LedgerEntry]:
        """Oldest first."""
        ...

    def erased_users(self, *, tenant_id: Optional[str] = None) -> Mapping[str, str]:
        """alias -> the time of the latest erasure of that user, for masking the audit trail."""
        ...
