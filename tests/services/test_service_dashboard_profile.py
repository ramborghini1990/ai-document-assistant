"""Characterization of the Avvisi KPI day counts (moved out of the UI) and of the company profile."""
import pytest

from app.services import profile
from app.services.dashboard import dashboard_kpis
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
