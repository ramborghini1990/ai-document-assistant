"""The per-(tenant, user) advisory lock of ADR 0020 (PostgreSQL only).

An erasure rewrites everything that names one user. Documents and conversations are tied to the `users` row by a foreign key,
so locking that row holds their writers back; a job's `requested_by` has no foreign key, so nothing else would make
`jobs.create` wait. This lock is the one both sides take: the erasure exclusively, a job creation shared (job creations do not
wait for each other). It is transaction-scoped: it ends with the commit or the rollback, so a pooled connection never carries
one to its next borrower. The key is a hash, so two subjects can share a key and then wait for each other: slower, never wrong.
Lock order: documents, then this lock, then the `users` row, then the dependent rows (ADR 0011).
"""
from __future__ import annotations

import json

from app.storage.pg_connection import PgSession

_EXCLUSIVE = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"
_SHARED = "SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))"


def user_key(tenant: str, user_id: str) -> str:
    """One text per tenant and user. A JSON list, so that no two pairs concatenate to the same key."""
    return json.dumps(["user", tenant, user_id])


def lock_user(db: PgSession, tenant: str, user_id: str, *, exclusive: bool) -> None:
    """Wait for, then hold until the end of the transaction, the lock of this user in this tenant."""
    db.execute(_EXCLUSIVE if exclusive else _SHARED, (user_key(tenant, user_id),))
