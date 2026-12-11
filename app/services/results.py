"""Frozen result DTOs returned by the services."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Mapping, Optional, Tuple

from app.storage.protocols import StoredDeadline, StoredJob

Route = Tuple[str, str]          # (module_id, schema_name)


@dataclass(frozen=True)
class IngestResult:
    document_id: str
    name: str
    chunks: int
    pages: int


@dataclass(frozen=True)
class ExtractionOutcome:
    """`errors` maps a display name to the failure message; `changed_routes` are the schemas whose stored
    results changed (the UI restarts their review grids); `routed_to` is the new document-id -> route map."""

    n_tasks: int
    total_records: int
    errors: Mapping[str, str]
    changed_routes: Tuple[Route, ...]
    routed_to: Mapping[str, Route]


@dataclass(frozen=True)
class ReviewOutcome:
    changed: bool
    saved_documents: int
    events: int


@dataclass(frozen=True)
class ReportBundle:
    """Excel and Word of one snapshot: same records, same timestamp."""

    xlsx: bytes
    docx: bytes
    docx_prefix: str
    generated_at: datetime


@dataclass(frozen=True)
class ModuleExports:
    xlsx: bytes
    docx: bytes
    prefix: str


@dataclass(frozen=True)
class DashboardKpis:
    active: int
    overdue: int
    due_soon: int
    deadlines: Tuple[StoredDeadline, ...]


@dataclass(frozen=True)
class KpiTrend:
    """Today's counts minus those observed on `since`, a day of the previous calendar month."""

    since: date
    active: int
    overdue: int
    due_soon: int


@dataclass(frozen=True)
class DeadlineOverview:
    """The Avvisi cards. `trend` is None when there is nothing to compare with."""

    kpis: DashboardKpis
    trend: Optional[KpiTrend]


@dataclass(frozen=True)
class ChannelStatus:
    name: str
    configured: bool
    missing_settings: Tuple[str, ...]


@dataclass(frozen=True)
class DispatchResult:
    stats: Mapping[str, int]
    errors: Tuple[str, ...]
    dry_run: bool


@dataclass(frozen=True)
class TenantDispatch:
    """One tenant of a scheduled run over all of them. `failed`: its run raised, and `stats` is empty."""

    tenant_id: str
    stats: Mapping[str, int]
    failed: bool = False


@dataclass(frozen=True)
class JobView:
    """A stored job plus its typed result: `ingestion` for an ingestion job and `extraction` for an extraction job, once
    it succeeded (otherwise both are `None`). Built strictly from the stored result: a missing key is a corrupt row."""

    job: StoredJob
    ingestion: Optional[IngestResult] = None
    extraction: Optional[ExtractionOutcome] = None


@dataclass(frozen=True)
class Candidate:
    """Where a searched string occurs in stored content (ADR 0020). It says where, never what: no text is returned.
    `source` is a table-like name (`document_pages`, `extraction_records`, `deadlines`, `documents`, `company_profile`)."""

    source: str
    document_id: Optional[str]
    location: str                    # a field, a schema and record key, a page number: opaque, for a human to open
    matches: int


@dataclass(frozen=True)
class PersonalDataExport:
    """Everything stored about one subject in the tenant, by source table (`sections`), or, for a text search, the places
    where the string occurs (`candidates`). Read only: producing it changes nothing."""

    kind: str
    generated_at: str
    sections: Mapping[str, Tuple[Mapping[str, Any], ...]]
    candidates: Tuple[Candidate, ...] = ()


@dataclass(frozen=True)
class ErasureReceipt:
    """What an erasure did and what it left on purpose (ADR 0020). It holds an alias and counts, never the erased value.
    `retained` are stable codes; `notice` is the user-facing sentence that goes with them."""

    kind: str
    alias: str
    ledger_id: str
    erased_at: str
    counts: Mapping[str, int]
    retained: Tuple[str, ...]
    notice: str
