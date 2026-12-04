"""Repository layer (ADR 0001, Prep Step 4): Protocols and SQLite implementations, tenant-scoped (ADR-012).

Startup order: `init_db()`, `ensure_alert_tables()`, then `ensure_storage_tables()`; after that
`build_sqlite_repositories()` returns the repositories.
"""
from app.storage.errors import AlertAlreadySent, DeadlineIdConflict, DocumentIdConflict, NotFound, StorageError
from app.storage.factory import Repositories, build_sqlite_repositories
from app.storage.protocols import (
    AlertLogRepository,
    ConversationRepository,
    DeadlineRepository,
    DocumentRepository,
    ExtractionRepository,
    JobRepository,
    ProfileRepository,
    RecipientRepository,
    ReviewEdit,
    ReviewEvent,
    ReviewRepository,
    StoredConversation,
    StoredDeadline,
    StoredDocument,
    StoredJob,
    StoredMessage,
    StoredProfile,
    StoredRecipient,
    UserDirectory,
)
from app.storage.schema import ensure_storage_tables

__all__ = [
    "AlertAlreadySent", "AlertLogRepository", "RecipientRepository", "StoredRecipient",
    "ConversationRepository", "StoredConversation", "StoredMessage",
    "DeadlineIdConflict", "DeadlineRepository", "DocumentIdConflict", "DocumentRepository",
    "ExtractionRepository", "JobRepository", "NotFound", "ProfileRepository", "Repositories", "ReviewEdit", "ReviewEvent", "ReviewRepository",
    "StorageError", "StoredDeadline", "StoredDocument", "StoredJob", "StoredProfile", "UserDirectory", "build_sqlite_repositories",
    "ensure_storage_tables",
]
