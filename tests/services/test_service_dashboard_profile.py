"""Characterization of the Avvisi KPI day counts (moved out of the UI) and of the company profile."""
import dataclasses
from datetime import date

import pytest

from app.services import profile
from app.services.dashboard import (capture_kpi_snapshot, dashboard_kpis, deadline_overview, kpi_trend,
                                    record_kpi_snapshot)
from app.storage.connection import connection


def _deadline(ctx, deadline_id, due, tenant=None):
    ctx.repos.deadlines.upsert(deadline_id, "iso_14001", "personnel_training", "data_scadenza_rinnovo",
                               f"obbligo {deadline_id}", due, [30], tenant_id=tenant)


@pytest.mark.offline
def test_kpi_counts_at_the_day_boundaries(ctx):
    # today is 2026-12-02: -1 day, today, +30 days, +31 days
    for i, due in enumerate(["2026-12-01", "2026-12-02", "2027-01-01", "2027-01-02"]):
        _deadline(ctx, f"d{i}", due)
    kpis = dashboard_kpis(ctx)
    assert (kpis.active, kpis.overdue, kpis.due_soon) == (4, 1, 2)
    assert [d.due_date for d in kpis.deadlines] == ["2026-12-01", "2026-12-02", "2027-01-01", "2027-01-02"]


@pytest.mark.offline
def test_malformed_due_date_counts_as_active_only(ctx):
    _deadline(ctx, "good", "2026-12-10")
    tenant = ctx.repos.deadlines.list_active()[0].tenant_id
    with connection() as conn:                       # a legacy row the validating repository would have refused
        conn.execute("INSERT INTO deadlines (id, module_id, schema_name, field_name, description, due_date, "
                     "thresholds, active, tenant_id) VALUES ('bad', 'm', 's', 'f', 'x', 'domani', '[30]', 1, ?)",
                     (tenant,))
    kpis = dashboard_kpis(ctx)
    assert (kpis.active, kpis.overdue, kpis.due_soon) == (2, 0, 1)


@pytest.mark.offline
def test_kpis_are_tenant_scoped_and_use_the_injected_today(ctx, other_tenant):
    _deadline(ctx, "mine", "2026-12-01")
    _deadline(other_tenant, "theirs", "2026-12-01", tenant="tenant-b")
    assert (dashboard_kpis(ctx).active, dashboard_kpis(ctx).overdue) == (1, 1)
    assert dashboard_kpis(other_tenant).active == 1


def _on(ctx, day):
    return dataclasses.replace(ctx, today=lambda: date.fromisoformat(day))


def _seen(ctx, day, active, overdue, due_soon, tenant=None):
    ctx.repos.kpis.record(day, active=active, overdue=overdue, due_soon=due_soon, tenant_id=tenant)


def _trend(ctx):
    return kpi_trend(ctx, dashboard_kpis(ctx))


@pytest.mark.offline
def test_trend_compares_with_the_snapshot_of_the_previous_calendar_month(ctx):
    for i, due in enumerate(["2026-12-01", "2026-12-02", "2027-01-01", "2027-01-02"]):
        _deadline(ctx, f"d{i}", due)
    _seen(ctx, "2026-11-28", 3, 2, 2)
    trend = _trend(ctx)                                             # today: active 4, overdue 1, due soon 2
    assert (trend.since, trend.active, trend.overdue, trend.due_soon) == (date(2026, 11, 28), 1, -1, 0)


@pytest.mark.offline
def test_trend_in_january_compares_with_december(ctx):
    _seen(ctx, "2026-12-31", 5, 0, 0)
    trend = _trend(_on(ctx, "2027-01-01"))
    assert (trend.since, trend.active) == (date(2026, 12, 31), -5)


@pytest.mark.offline
def test_no_snapshot_of_last_month_means_no_trend(ctx):
    _deadline(ctx, "d", "2026-12-10")
    assert _trend(ctx) is None
    _seen(ctx, "2026-10-31", 9, 9, 9)                               # two months back is not "last month"
    _seen(ctx, "2026-12-01", 7, 7, 7)                               # nor is an earlier day of this month
    assert _trend(ctx) is None


@pytest.mark.offline
def test_trend_from_zero_is_an_absolute_difference(ctx):
    _deadline(ctx, "d", "2026-12-01")
    _seen(ctx, "2026-11-30", 0, 0, 0)
    trend = _trend(ctx)
    assert (trend.active, trend.overdue, trend.due_soon) == (1, 1, 0)


@pytest.mark.offline
def test_trend_never_reads_another_tenants_snapshot(ctx, other_tenant):
    _seen(other_tenant, "2026-11-30", 4, 4, 4, tenant="tenant-b")
    assert _trend(ctx) is None
    assert _trend(other_tenant).active == -4


@pytest.mark.offline
def test_a_recorded_snapshot_is_what_next_month_compares_with(ctx, other_tenant):
    _deadline(ctx, "d", "2026-12-01")
    record_kpi_snapshot(ctx, dashboard_kpis(ctx))
    january = _on(ctx, "2027-01-15")
    trend = _trend(january)
    assert (trend.since, trend.active, trend.overdue) == (date(2026, 12, 2), 0, 0)
    assert ctx.repos.kpis.get("2026-12", tenant_id="tenant-b") is None


@pytest.mark.offline
def test_capture_reports_a_failure_instead_of_raising(ctx, caplog):
    class Broken:
        def record(self, *args, **kwargs):
            raise OSError("store unavailable")

    broken = dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, kpis=Broken()))
    assert capture_kpi_snapshot(broken) is False
    assert "kpi_snapshot_failed" in caplog.text
    assert capture_kpi_snapshot(ctx) is True
    assert ctx.repos.kpis.get("2026-12", tenant_id=ctx.tenant_id).taken_on == "2026-12-02"


@pytest.mark.offline
def test_the_overview_counts_records_and_compares(ctx):
    _deadline(ctx, "d", "2026-12-01")
    _seen(ctx, "2026-11-30", 0, 0, 0)
    overview = deadline_overview(ctx)
    assert (overview.kpis.active, overview.trend.active) == (1, 1)
    assert ctx.repos.kpis.get("2026-12", tenant_id=ctx.tenant_id).active == 1


@pytest.mark.offline
def test_the_overview_still_counts_when_the_snapshot_store_fails(ctx, caplog):
    class Broken:
        def record(self, *args, **kwargs):
            raise OSError("store unavailable")

        def get(self, *args, **kwargs):
            raise OSError("store unavailable")

    _deadline(ctx, "d", "2026-12-01")
    overview = deadline_overview(dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, kpis=Broken())))
    assert (overview.kpis.active, overview.kpis.overdue, overview.trend) == (1, 1, None)
    assert "kpi_snapshot_failed" in caplog.text and "kpi_trend_failed" in caplog.text


BLANK = {"company_name": "", "vat_number": "", "address": "", "rsga_name": "", "technical_director": ""}


@pytest.mark.offline
def test_profile_loads_persisted_values_after_restart(ctx):
    assert profile.load_profile(ctx) == BLANK
    profile.save_profile(ctx, "inambiente S.r.l.", "IT123", "Via Roma 1", "Anna Bianchi", "Luca Verdi")
    assert profile.load_profile(ctx)["company_name"] == "inambiente S.r.l."      # a fresh session reads it back


@pytest.mark.offline
def test_profile_save_trims_values_and_returns_only_the_report_keys(ctx):
    saved = profile.save_profile(ctx, "  Acme  ", " 123 ", "  via x ", " ", "  dir ")
    assert saved == {"company_name": "Acme", "vat_number": "123", "address": "via x", "rsga_name": "",
                     "technical_director": "dir"}


@pytest.mark.offline
def test_a_tenant_without_a_profile_gets_blanks_not_the_defaults(ctx, other_tenant):
    profile.save_profile(ctx, "Azienda di casa")
    assert profile.load_profile(other_tenant) == BLANK
    profile.save_profile(other_tenant, "Altra azienda")
    assert profile.load_profile(ctx)["company_name"] == "Azienda di casa"
    assert profile.load_profile(other_tenant)["company_name"] == "Altra azienda"
