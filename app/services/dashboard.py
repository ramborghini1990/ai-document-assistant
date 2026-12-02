"""Deadline KPIs of the Avvisi page. Pure day arithmetic on the tenant's active deadlines, `today` injected."""
from __future__ import annotations

from datetime import date

from app.services.context import ServiceContext
from app.services.results import DashboardKpis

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
