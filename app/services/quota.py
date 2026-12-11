"""Per-tenant monthly quota of model operations (ADR 0021).

A quota counts *delivered operations*, not provider HTTP requests: a key rotation or a retry inside one operation is one
unit, and an operation that fails is given back. The limits come from the configuration (`get_model_quota_limits`, read on
every call); the counters live in `repos.usage`, where "add if it still fits" is one atomic step, so the API, the workers
and the scheduler can never take more than the limit between them.

- `reserve` takes the units before the model is called and raises `QuotaExceeded` when they do not fit: nothing was spent.
- `metered` is `reserve` plus the refund of the whole reservation when the work inside raises.
- `refund` gives units back to the month they were taken from. It never raises: a refund that cannot be written is logged
  and the counter stays over-counted (the safe side), and it never hides the failure that caused it.
- `require_available` only checks, for a caller that knows how many units it will need and wants to refuse before it does
  any work (it takes nothing, so `reserve` still decides).

A worker thread never calls this module: the reservation and the refund are made on the calling thread.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator, Optional

from app.config import get_model_quota_limits
from app.domain.quota import QuotaKind, Reservation, period_of
from app.services.context import ServiceContext
from app.services.errors import QuotaExceeded
from app.storage.tenancy import resolve_tenant

logger = logging.getLogger(__name__)


def _limit(tenant: str, kind: QuotaKind) -> Optional[int]:
    return get_model_quota_limits().limit_for(tenant, kind)


def reserve(ctx: ServiceContext, kind: QuotaKind, units: int = 1) -> Reservation:
    """Take `units` from the tenant's month. `QuotaExceeded` when they do not fit (the counter is unchanged), `ValueError`
    for a bad quota configuration or a number of units below 1; nothing is taken then."""
    tenant = resolve_tenant(ctx.tenant_id)
    period = period_of(ctx.today())
    limit = _limit(tenant, kind)
    if not ctx.repos.usage.reserve(period, kind.value, units, limit=limit, tenant_id=tenant):
        assert limit is not None                      # without a limit a reservation always fits
        raise QuotaExceeded(kind, period, limit=limit, used=ctx.repos.usage.used(period, kind.value, tenant_id=tenant))
    return Reservation(tenant, period, kind, units)


def require_available(ctx: ServiceContext, kind: QuotaKind, units: int = 1) -> None:
    """`QuotaExceeded` unless `units` more would fit now. Takes nothing: a later `reserve` can still be refused."""
    tenant = resolve_tenant(ctx.tenant_id)
    period = period_of(ctx.today())
    limit = _limit(tenant, kind)
    if limit is None:
        return
    used = ctx.repos.usage.used(period, kind.value, tenant_id=tenant)
    if used + units > limit:
        raise QuotaExceeded(kind, period, limit=limit, used=used)


def refund(ctx: ServiceContext, reservation: Reservation, units: Optional[int] = None) -> None:
    """Give back `units` of `reservation` (all of it by default) to the month it was taken from. Never raises."""
    count = reservation.units if units is None else min(units, reservation.units)
    if count < 1:
        return
    try:
        ctx.repos.usage.release(reservation.period, reservation.kind.value, count, tenant_id=reservation.tenant_id)
    except Exception:  # noqa: BLE001 - over-counting is the safe side, and the caller has a failure of its own to report
        logger.warning("quota_refund_failed kind=%s period=%s units=%s", reservation.kind.value, reservation.period,
                       count, exc_info=True)


@contextmanager
def metered(ctx: ServiceContext, kind: QuotaKind, units: int = 1) -> Iterator[Reservation]:
    """Reserve before the block and keep the units when it ends; give all of them back when it raises."""
    reservation = reserve(ctx, kind, units)
    try:
        yield reservation
    except BaseException:
        refund(ctx, reservation)
        raise
