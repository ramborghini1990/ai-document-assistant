"""Per-tenant model quota (ADR 0021): what is metered, the limits, and the receipt of a reservation. Stdlib only.

A quota counts *delivered model operations* per tenant and calendar month, not provider HTTP requests: a key rotation
or a provider retry inside one operation is not counted again, and an operation that fails is given back.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Dict, Mapping, Optional


class QuotaKind(str, Enum):
    """One metered operation. The values are the names used in the configuration and in the stored rows."""

    EXTRACTION = "extraction"      # one (document, schema) structured extraction
    EMBEDDING = "embedding"        # one embedding request (a sub-batch of chunks) while a document is ingested
    ANSWER = "answer"              # one chat answer, with the embedding of its question


#: `None` is "no limit"; `0` is "none allowed".
Limit = Optional[int]


@dataclass(frozen=True)
class QuotaLimits:
    """Monthly limits: `defaults` for every tenant, `overrides` per tenant id (an override of `None` lifts the limit of
    that tenant for that kind). A kind with neither is unlimited."""

    defaults: Mapping[QuotaKind, Limit] = field(default_factory=dict)
    overrides: Mapping[str, Mapping[QuotaKind, Limit]] = field(default_factory=dict)

    def limit_for(self, tenant_id: str, kind: QuotaKind) -> Limit:
        own = self.overrides.get(tenant_id)
        if own is not None and kind in own:
            return own[kind]
        return self.defaults.get(kind)

    @property
    def enforced(self) -> bool:
        """True when some tenant or kind has a limit (a counter is kept either way)."""
        return any(v is not None for v in self.defaults.values()) or any(
            v is not None for per_tenant in self.overrides.values() for v in per_tenant.values())


@dataclass(frozen=True)
class Reservation:
    """Units taken from one tenant's month. Carries its own `period`, so a refund after midnight of the last day of the
    month still goes back to the month it was taken from."""

    tenant_id: str
    period: str
    kind: QuotaKind
    units: int


@dataclass(frozen=True)
class QuotaUsage:
    """One tenant's month for one kind, as reported to a person: `limit` is `None` when unlimited."""

    kind: QuotaKind
    period: str
    used: int
    limit: Limit

    @property
    def remaining(self) -> Optional[int]:
        return None if self.limit is None else max(self.limit - self.used, 0)


def period_of(day: date) -> str:
    """`YYYY-MM` of a calendar day."""
    return f"{day.year:04d}-{day.month:02d}"


def parse_kinds(raw: Mapping[str, Limit], owner: str) -> Dict[QuotaKind, Limit]:
    """`{kind name: limit}` as written in a configuration, with every name and limit checked. Raises `ValueError` naming
    `owner` for an unknown kind or a limit that is neither a non-negative whole number nor `None`."""
    known = {k.value: k for k in QuotaKind}
    out: Dict[QuotaKind, Limit] = {}
    for name, limit in raw.items():
        if name not in known:
            raise ValueError(f"{owner}: unknown quota kind {name!r} (use {', '.join(sorted(known))}).")
        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
            raise ValueError(f"{owner}: the limit of {name!r} must be a whole number of at least 0 or null (got {limit!r}).")
        out[known[name]] = limit
    return out
