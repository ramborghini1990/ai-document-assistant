"""Repository layer (ADR 0001, Prep Step 4): Protocols and SQLite implementations, tenant-scoped (ADR-012).

Startup order: `init_db()`, `ensure_alert_tables()`, then `ensure_storage_tables()`; after that
`build_sqlite_repositories()` returns the five repositories.
"""
from app.storage.errors import DeadlineIdConflict, DocumentIdConflict, NotFound, StorageError
from app.storage.factory import Repositories, build_sqlite_repositories
from app.storage.protocols import (
    DeadlineRepository,
    DocumentRepository,
    ExtractionRepository,
    JobRepository,
    ReviewEdit,
    ReviewEvent,
    ReviewRepository,
    StoredDeadline,
    StoredDocument,
    StoredJob,
    UserDirectory,
)
from app.storage.schema import ensure_storage_tables

__all__ = [
    "DeadlineIdConflict", "DeadlineRepository", "DocumentIdConflict", "DocumentRepository",
    "ExtractionRepository", "JobRepository", "NotFound", "Repositories", "ReviewEdit", "ReviewEvent", "ReviewRepository",
    "StorageError", "StoredDeadline", "StoredDocument", "StoredJob", "UserDirectory", "build_sqlite_repositories",
    "ensure_storage_tables",
]
