"""Errors raised by the storage layer.

Isolation failures are loud: a repository never answers with another tenant's data and never overwrites a
row it does not own.
"""


class StorageError(Exception):
    """Base class for storage-layer failures."""


class NotFound(StorageError, LookupError):
    """The document (or other row) does not exist for this tenant. A row of another tenant counts as not found."""


class DocumentIdConflict(StorageError):
    """A document id is already taken (by this or by another tenant). The existing row is left untouched."""


class DeadlineIdConflict(StorageError):
    """A deadline id is already owned by another tenant. The existing row is left untouched."""


class AlertAlreadySent(StorageError):
    """A `sent` entry for this deadline, due date, threshold, channel and recipient is already logged."""


class ErasureBlocked(StorageError):
    """A personal data erasure was refused because something still depends on the subject (a job that is queued or
    running, an alert that is being sent). Nothing was changed; the caller retries when it has finished (ADR 0020)."""


class EmbeddingDimensionMismatch(StorageError):
    """New vectors have another dimension than the ones stored for this embedding model. Nothing was written."""


class ResultConflict(StorageError):
    """The stored extraction results changed after the caller read them. Nothing was written (ADR 0011)."""


class DocumentsNotIndexed(StorageError):
    """Live documents of the search scope hold no vectors of the configured embedding model. The search is refused: an
    answer from the other documents only would look complete."""


class MigrationError(StorageError):
    """The data migration cannot run, or had to be undone (ADR 0005). No row was written."""


class MigrationRolledBack(MigrationError):
    """The migration transaction started and was rolled back: the target changed under it, or the read-back differs."""
