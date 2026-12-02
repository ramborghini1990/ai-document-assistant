"""Typed service errors. Services raise these; the presentation layer decides how to show them."""
from __future__ import annotations

from typing import Tuple

from app.storage.errors import NotFound as NotFound      # re-exported: the UI imports errors from services only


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
