"""Deadline KPIs of the Avvisi page and their month-over-month change. Pure day arithmetic on the tenant's active
deadlines, `today` injected.

The past cannot be rebuilt from the deadlines (a re-sync moves a date, a removal leaves no time stamp), so the trend
compares with what was observed and saved then: one snapshot per tenant and month (ADR 0014). No snapshot of the
previous month means no trend; nothing is estimated.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Optional

from app.services.context import ServiceContext
from app.services.results import DashboardKpis, DeadlineOverview, KpiTrend

logger = logging.getLogger(__name__)

SOON_DAYS = 30


def dashboard_kpis(ctx: ServiceContext) -> DashboardKpis:
    """`overdue`: due before today. `due_soon`: due today up to 30 days ahead. A deadline whose date cannot be
    read still counts as active and in neither bucket (never guessed)."""
    deadlines = tuple(ctx.repos.deadlines.list_active(tenant_id=ctx.tenant_id))
    today = ctx.today()
    overdue = soon = 0
    for item in deadlines:
        try:
            days = (date.fromisoformat(item.due_date) - today).days
        except (ValueError, TypeError):
            continue
        overdue += days < 0
        soon += 0 <= days <= SOON_DAYS
    return DashboardKpis(active=len(deadlines), overdue=overdue, due_soon=soon, deadlines=deadlines)


def record_kpi_snapshot(ctx: ServiceContext, kpis: DashboardKpis) -> None:
    """Save today's counts as this month's observation; a later day of the month replaces an earlier one."""
    ctx.repos.kpis.record(ctx.today().isoformat(), active=kpis.active, overdue=kpis.overdue,
                          due_soon=kpis.due_soon, tenant_id=ctx.tenant_id)


def capture_kpi_snapshot(ctx: ServiceContext, kpis: Optional[DashboardKpis] = None) -> bool:
    """Save the counts (taken now unless given): a failure is logged and never stops the caller."""
    try:
        record_kpi_snapshot(ctx, dashboard_kpis(ctx) if kpis is None else kpis)
    except Exception:  # noqa: BLE001 - a lost observation must not silence alerts
        logger.exception("kpi_snapshot_failed tenant=%s", ctx.tenant_id)
        return False
    return True


def kpi_trend(ctx: ServiceContext, kpis: DashboardKpis) -> Optional[KpiTrend]:
    """`kpis` minus the snapshot of the previous calendar month, or None when that month was never observed."""
    last_month = (ctx.today().replace(day=1) - timedelta(days=1)).isoformat()[:7]
    earlier = ctx.repos.kpis.get(last_month, tenant_id=ctx.tenant_id)
    if earlier is None:
        return None
    return KpiTrend(since=date.fromisoformat(earlier.taken_on), active=kpis.active - earlier.active,
                    overdue=kpis.overdue - earlier.overdue, due_soon=kpis.due_soon - earlier.due_soon)


def deadline_overview(ctx: ServiceContext) -> DeadlineOverview:
    """What opening the Avvisi page does: count, save the observation, compare with last month. The counts are the
    page; a failing snapshot store costs only the observation and the comparison."""
    kpis = dashboard_kpis(ctx)
    capture_kpi_snapshot(ctx, kpis)
    try:
        trend = kpi_trend(ctx, kpis)
    except Exception:  # noqa: BLE001 - no comparison is shown, never a guessed one
        logger.exception("kpi_trend_failed tenant=%s", ctx.tenant_id)
        trend = None
    return DeadlineOverview(kpis=kpis, trend=trend)
