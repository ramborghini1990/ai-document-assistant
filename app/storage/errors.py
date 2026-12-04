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


class MigrationError(StorageError):
    """The data migration cannot run, or had to be undone (ADR 0005). No row was written."""


class MigrationRolledBack(MigrationError):
    """The migration transaction started and was rolled back: the target changed under it, or the read-back differs."""
