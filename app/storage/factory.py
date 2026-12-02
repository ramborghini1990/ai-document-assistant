"""Assembly of the SQLite repositories. Typing the result with the Protocols makes mypy verify that each
implementation satisfies its contract."""
from __future__ import annotations

from dataclasses import dataclass

from app.storage.clock import Clock, system_clock
from app.storage.protocols import (DeadlineRepository, DocumentRepository, ExtractionRepository, JobRepository,
                                   ReviewRepository)
from app.storage.sqlite_deadlines import SqliteDeadlineRepository
from app.storage.sqlite_documents import SqliteDocumentRepository
from app.storage.sqlite_extractions import SqliteExtractionRepository
from app.storage.sqlite_jobs import SqliteJobRepository
from app.storage.sqlite_reviews import SqliteReviewRepository


@dataclass(frozen=True)
class Repositories:
    documents: DocumentRepository
    extractions: ExtractionRepository
    reviews: ReviewRepository
    deadlines: DeadlineRepository
    jobs: JobRepository


def build_sqlite_repositories(clock: Clock = system_clock) -> Repositories:
    """The tables must exist: call `ensure_storage_tables()` once at startup (after `init_db()` and
    `ensure_alert_tables()`)."""
    return Repositories(
        documents=SqliteDocumentRepository(clock),
        extractions=SqliteExtractionRepository(clock),
        reviews=SqliteReviewRepository(clock),
        deadlines=SqliteDeadlineRepository(),
        jobs=SqliteJobRepository(clock),
    )
