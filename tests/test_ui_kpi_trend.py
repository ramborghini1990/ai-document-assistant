"""The month-over-month change on the three deadline cards of the Avvisi page (ADR 0014). The page uses the real date."""
from datetime import date, timedelta

import pytest
import streamlit as st

from app.services.bootstrap import ensure_schema
from app.storage.factory import build_repositories
from ui_support import ALERTS, go, signed_in, use_jwt

LABELS = ("Scadenze attive", "Scadute", "Entro 30 giorni")


@pytest.fixture(autouse=True)
def jwt_ui(monkeypatch, tmp_path):
    use_jwt(monkeypatch, tmp_path)
    yield monkeypatch
    st.cache_resource.clear()


@pytest.fixture
def repos():
    ensure_schema()
    return build_repositories()


def _last_month():
    return date.today().replace(day=1) - timedelta(days=1)


def _deadlines(repos, *days_from_today, tenant="default"):
    for i, days in enumerate(days_from_today):
        repos.deadlines.upsert(f"{tenant}-{i}", "iso_14001", "personnel_training", "data_scadenza_rinnovo",
                               f"obbligo {i}", (date.today() + timedelta(days=days)).isoformat(), [30],
                               tenant_id=tenant)


def _cards(at):
    found = {m.label: m for m in at.metric if m.label in LABELS}
    return [found[label] for label in LABELS]


@pytest.mark.offline
def test_without_a_snapshot_of_last_month_the_cards_show_no_change(repos):
    _deadlines(repos, -1, 5)
    cards = _cards(go(signed_in("rsga"), ALERTS))
    assert [str(c.value) for c in cards] == ["2", "1", "1"]
    assert [c.delta for c in cards] == ["", "", ""]


@pytest.mark.offline
def test_opening_the_page_saves_todays_observation(repos):
    _deadlines(repos, -1, 5)
    go(signed_in("viewer"), ALERTS)
    seen = repos.kpis.get(date.today().isoformat()[:7], tenant_id="default")
    assert (seen.taken_on, seen.active, seen.overdue, seen.due_soon) == (date.today().isoformat(), 2, 1, 1)


@pytest.mark.offline
@pytest.mark.parametrize("role", ["admin", "viewer"])
def test_the_cards_show_the_change_since_last_months_observation(repos, role):
    _deadlines(repos, -1, 5)
    earlier = _last_month()
    repos.kpis.record(earlier.isoformat(), active=1, overdue=3, due_soon=1, tenant_id="default")
    cards = _cards(go(signed_in(role), ALERTS))
    assert [c.delta for c in cards] == ["+1", "-2", "Invariato"]
    assert all(f"{earlier:%d/%m/%Y}" in c.proto.delta_description for c in cards)


@pytest.mark.offline
def test_another_tenants_history_is_never_compared(repos):
    _deadlines(repos, 5)
    repos.kpis.record(_last_month().isoformat(), active=9, overdue=9, due_soon=9, tenant_id="altra")
    assert [c.delta for c in _cards(go(signed_in("admin"), ALERTS))] == ["", "", ""]
