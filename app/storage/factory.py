"""Assembly of the repositories, SQLite or PostgreSQL (`DATABASE_URL`, ADR 0004). Typing the result with the
Protocols makes mypy verify that each implementation satisfies its contract."""
from __future__ import annotations

from dataclasses import dataclass

from app.config import get_database_url
from app.storage.clock import Clock, system_clock
from app.storage.pg_alerts import PostgresAlertLogRepository, PostgresRecipientRepository
from app.storage.pg_connection import Connect
from app.storage.pg_connection import connection as pg_connect
from app.storage.pg_conversations import PostgresConversationRepository
from app.storage.pg_deadlines import PostgresDeadlineRepository
from app.storage.pg_documents import PostgresDocumentRepository
from app.storage.pg_extractions import PostgresExtractionRepository
from app.storage.pg_jobs import PostgresJobRepository
from app.storage.pg_kpis import PostgresKpiSnapshotRepository
from app.storage.pg_outbox import PostgresAlertOutboxRepository
from app.storage.pg_privacy import PostgresPrivacyRepository
from app.storage.pg_profiles import PostgresProfileRepository
from app.storage.pg_reviews import PostgresReviewRepository
from app.storage.pg_tenants import PostgresTenantDirectory
from app.storage.pg_usage import PostgresModelUsageRepository
from app.storage.pg_users import PostgresUserDirectory
from app.storage.protocols import (AlertLogRepository, AlertOutboxRepository, ConversationRepository,
                                   DeadlineRepository, DocumentRepository, ExtractionRepository, JobRepository,
                                   KpiSnapshotRepository, ModelUsageRepository, PrivacyRepository,
                                   ProfileRepository, RecipientRepository, ReviewRepository, TenantDirectory,
                                   UserDirectory)
from app.storage.sqlite_alerts import SqliteAlertLogRepository, SqliteRecipientRepository
from app.storage.sqlite_conversations import SqliteConversationRepository
from app.storage.sqlite_deadlines import SqliteDeadlineRepository
from app.storage.sqlite_documents import SqliteDocumentRepository
from app.storage.sqlite_extractions import SqliteExtractionRepository
from app.storage.sqlite_jobs import SqliteJobRepository
from app.storage.sqlite_kpis import SqliteKpiSnapshotRepository
from app.storage.sqlite_outbox import SqliteAlertOutboxRepository
from app.storage.sqlite_privacy import SqlitePrivacyRepository
from app.storage.sqlite_profiles import SqliteProfileRepository
from app.storage.sqlite_reviews import SqliteReviewRepository
from app.storage.sqlite_tenants import SqliteTenantDirectory
from app.storage.sqlite_usage import SqliteModelUsageRepository
from app.storage.sqlite_users import SqliteUserDirectory


@dataclass(frozen=True)
class Repositories:
    documents: DocumentRepository
    extractions: ExtractionRepository
    reviews: ReviewRepository
    deadlines: DeadlineRepository
    jobs: JobRepository
    users: UserDirectory
    profiles: ProfileRepository
    conversations: ConversationRepository
    recipients: RecipientRepository
    alert_log: AlertLogRepository
    outbox: AlertOutboxRepository
    kpis: KpiSnapshotRepository
    privacy: PrivacyRepository
    usage: ModelUsageRepository


def build_sqlite_repositories(clock: Clock = system_clock) -> Repositories:
    """The tables must exist: call `ensure_storage_tables()` once at startup (after `init_db()` and
    `ensure_alert_tables()`)."""
    return Repositories(
        documents=SqliteDocumentRepository(clock),
        extractions=SqliteExtractionRepository(clock),
        reviews=SqliteReviewRepository(clock),
        deadlines=SqliteDeadlineRepository(),
        jobs=SqliteJobRepository(clock),
        users=SqliteUserDirectory(),
        profiles=SqliteProfileRepository(clock),
        conversations=SqliteConversationRepository(clock),
        recipients=SqliteRecipientRepository(),
        alert_log=SqliteAlertLogRepository(clock),
        outbox=SqliteAlertOutboxRepository(clock),
        kpis=SqliteKpiSnapshotRepository(),
        privacy=SqlitePrivacyRepository(clock),
        usage=SqliteModelUsageRepository(),
    )


def build_postgres_repositories(clock: Clock = system_clock, connect: Connect = pg_connect) -> Repositories:
    """Building connects to nothing. The tables must exist: call `ensure_postgres_tables()` once at startup."""
    return Repositories(
        documents=PostgresDocumentRepository(clock, connect),
        extractions=PostgresExtractionRepository(clock, connect),
        reviews=PostgresReviewRepository(clock, connect),
        deadlines=PostgresDeadlineRepository(connect),
        jobs=PostgresJobRepository(clock, connect),
        users=PostgresUserDirectory(connect),
        profiles=PostgresProfileRepository(clock, connect),
        conversations=PostgresConversationRepository(clock, connect),
        recipients=PostgresRecipientRepository(connect),
        alert_log=PostgresAlertLogRepository(clock, connect),
        outbox=PostgresAlertOutboxRepository(clock, connect),
        kpis=PostgresKpiSnapshotRepository(connect),
        privacy=PostgresPrivacyRepository(clock, connect),
        usage=PostgresModelUsageRepository(connect),
    )


def build_tenant_directory() -> TenantDirectory:
    """For the scheduled alert run only (ADR 0012); the backend `DATABASE_URL` selects. Building connects to nothing."""
    if get_database_url() is None:
        return SqliteTenantDirectory()
    return PostgresTenantDirectory()


def build_repositories(clock: Clock = system_clock) -> Repositories:
    """The backend `DATABASE_URL` selects: unset means SQLite; a blank or unsupported value raises."""
    if get_database_url() is None:
        return build_sqlite_repositories(clock)
    return build_postgres_repositories(clock)
