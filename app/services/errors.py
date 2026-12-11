"""Typed service errors. Services raise these; the presentation layer decides how to show them."""
from __future__ import annotations

from typing import Tuple

from app.domain.quota import QuotaKind

# re-exported: presentation layers (UI, API) import errors from services only
from app.storage.errors import DeadlineIdConflict as DeadlineIdConflict
from app.storage.errors import DocumentIdConflict as DocumentIdConflict
from app.storage.errors import ErasureBlocked as ErasureBlocked
from app.storage.errors import NotFound as NotFound


class ServiceError(Exception):
    """Base class of every error raised on purpose by a service."""


class UnreadableDocument(ServiceError):
    """The file produced no readable text or no valid chunk. Nothing was persisted."""


class NoDocuments(ServiceError):
    """The operation needs at least one active document and the workspace has none."""


class AmbiguousDocumentNames(ServiceError):
    """Two documents of the same workspace share a display name, so name-keyed legacy structures would collide."""


class UnknownRoute(ServiceError):
    """A routing choice names a (module, schema) that is not in the registry. It is never guessed or remapped."""


class ReviewRejected(ServiceError):
    """A review save was refused before anything was written (bad row, unknown document, no reviewer)."""


class StaleGrid(ServiceError):
    """A review save was built on an out-of-date grid: the stored records changed since the caller read them. Nothing was
    written; the caller must reload the grid and redo its edits."""


class ExtractionFailed(ServiceError):
    """An extraction request was invalid (unknown module or schema, document not in the workspace)."""


class InvalidRecipient(ServiceError):
    """The channel or address of an alert recipient is not acceptable."""


class DispatchBlocked(ServiceError):
    """A live send was requested while the readiness check reports blockers. Nothing was sent."""

    def __init__(self, blockers: Tuple[str, ...]) -> None:
        super().__init__("Invio non eseguito: " + " ".join(blockers))
        self.blockers = blockers


class AnswerFailed(ServiceError):
    """Retrieval or answer generation failed. No message of the exchange was saved."""


class AuthenticationFailed(ServiceError):
    """No usable bearer token: missing, invalid or expired (ADR 0009)."""


class AccessDenied(ServiceError):
    """The caller may not do this: the token names no usable tenant, identity or role, or the role lacks the permission."""


class AuthUnavailable(ServiceError):
    """Tokens cannot be verified right now (the verification keys are unreachable). Nobody is let in."""


class JobsUnavailable(ServiceError):
    """Background jobs cannot be used right now: no queue is configured, or the queue (broker) refused the job.
    Nothing is left running; a job row that was already created is marked failed."""


class ErasureNotConfigured(ServiceError):
    """`ERASURE_KEY` is missing or unusable, so no alias can be made. Nothing was read for erasure and nothing was changed
    (ADR 0020). The message never names the value."""


class QuotaExceeded(ServiceError):
    """The tenant has used its monthly allowance of this kind of model operation (ADR 0021). Raised before the model is
    called, so nothing was spent and nothing was changed."""

    def __init__(self, kind: QuotaKind, period: str, *, limit: int, used: int) -> None:
        super().__init__(f"Limite mensile raggiunto per le operazioni del modello ({kind.value}): {used} su {limit} "
                         f"utilizzate nel mese {period}. Riprova il mese prossimo o chiedi un limite più alto.")
        self.kind = kind
        self.period = period
        self.limit = limit
        self.used = used
