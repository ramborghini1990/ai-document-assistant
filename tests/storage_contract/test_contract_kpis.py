"""KpiSnapshotRepository on every backend: one row per tenant and calendar month, the latest observation of that month
(ADR 0014). Stored and returned as given; nothing is computed here."""
import pytest


def _record(kpis, taken_on, active=5, overdue=1, due_soon=2, tenant="a"):
    kpis.record(taken_on, active=active, overdue=overdue, due_soon=due_soon, tenant_id=tenant)


def _figures(row):
    return (row.taken_on, row.active, row.overdue, row.due_soon)


@pytest.mark.offline
def test_a_month_without_an_observation_is_none(backend):
    assert backend.repos.kpis.get("2026-11", tenant_id="a") is None


@pytest.mark.offline
def test_an_observation_is_the_row_of_its_month(backend):
    kpis = backend.repos.kpis
    _record(kpis, "2026-11-30", 7, 0, 3)
    stored = kpis.get("2026-11", tenant_id="a")
    assert (stored.tenant_id, stored.month, *_figures(stored)) == ("a", "2026-11", "2026-11-30", 7, 0, 3)
    assert kpis.get("2026-12", tenant_id="a") is None


@pytest.mark.offline
def test_a_later_or_same_day_observation_replaces_and_an_earlier_one_changes_nothing(backend):
    kpis = backend.repos.kpis
    _record(kpis, "2026-11-10", 1, 0, 0)
    _record(kpis, "2026-11-20", 2, 1, 0)
    _record(kpis, "2026-11-20", 3, 2, 1)
    _record(kpis, "2026-11-01", 99, 99, 0)                          # a slow writer with an older reading
    assert _figures(kpis.get("2026-11", tenant_id="a")) == ("2026-11-20", 3, 2, 1)


@pytest.mark.offline
def test_months_and_tenants_are_separate(backend):
    kpis = backend.repos.kpis
    _record(kpis, "2026-11-30", 1, 0, 0)
    _record(kpis, "2026-12-01", 2, 0, 0)
    _record(kpis, "2026-11-30", 9, 0, 0, tenant="b")
    assert kpis.get("2026-11", tenant_id="a").active == 1
    assert kpis.get("2026-12", tenant_id="a").active == 2
    assert kpis.get("2026-11", tenant_id="b").active == 9


@pytest.mark.offline
@pytest.mark.parametrize("taken_on", ["2026-13-01", "2026-11", "30/11/2026", "2026-11-30T10:00:00", "", None])
def test_a_bad_observation_day_writes_nothing(backend, taken_on):
    with pytest.raises(ValueError, match="taken_on"):
        _record(backend.repos.kpis, taken_on)
    assert backend.sql("SELECT COUNT(*) AS total FROM kpi_snapshots") == [{"total": 0}]


@pytest.mark.offline
@pytest.mark.parametrize("figure", ["active", "overdue", "due_soon"])
@pytest.mark.parametrize("bad", [-1, True, 1.5, "1", None])
def test_a_figure_that_is_not_a_count_writes_nothing(backend, figure, bad):
    with pytest.raises(ValueError, match=figure):
        _record(backend.repos.kpis, "2026-11-30", **{figure: bad})
    assert backend.repos.kpis.get("2026-11", tenant_id="a") is None


@pytest.mark.offline
@pytest.mark.parametrize("month", ["2026-1", "2026-13", "2026-11-01", "11-2026", "", None])
def test_a_month_of_another_shape_is_refused(backend, month):
    with pytest.raises(ValueError, match="month"):
        backend.repos.kpis.get(month, tenant_id="a")
