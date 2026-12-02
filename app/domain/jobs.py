"""Vocabulary of background jobs (ADR 0003). Pure stdlib, like the rest of `app/domain`.

`JobStatus` describes the lifecycle of a job. It has nothing to do with `FieldStatus` (the contract of a field value,
CLAUDE.md §5) and the two never mix.
"""
from __future__ import annotations

from enum import Enum
from typing import FrozenSet


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


TERMINAL_STATUSES: FrozenSet[JobStatus] = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED})


class JobKind(str, Enum):
    """What a job runs. Each kind calls one existing service unchanged. There is deliberately no alert-dispatch kind:
    ADR-009 needs an outbox and a distributed lock first."""

    INGEST_DOCUMENT = "ingest_document"
    EXTRACT_MANUAL = "extract_manual"
    EXTRACT_PIPELINE = "extract_pipeline"
