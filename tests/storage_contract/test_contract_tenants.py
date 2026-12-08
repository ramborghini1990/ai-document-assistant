"""The tenant directory on every backend (ADR 0012): which tenants have an active deadline, and nothing else. It is the
scheduler's one cross-tenant read."""
import pytest

from app.storage.pg_tenants import PostgresTenantDirectory
from app.storage.sqlite_tenants import SqliteTenantDirectory


def _directory(backend):
    return SqliteTenantDirectory() if backend.name == "sqlite" else PostgresTenantDirectory()


def _deadline(backend, deadline_id, tenant):
    backend.repos.deadlines.upsert(deadline_id, "m", "s", "f", "d", "2027-01-31", [30], tenant_id=tenant)


@pytest.mark.offline
def test_each_tenant_with_an_active_deadline_is_listed_once_and_sorted(backend):
    for deadline_id, tenant in (("1", "beta"), ("2", "alfa"), ("3", "beta"), ("4", "Zeta")):
        _deadline(backend, deadline_id, tenant)
    assert _directory(backend).tenants_with_active_deadlines() == ["Zeta", "alfa", "beta"]


@pytest.mark.offline
def test_a_tenant_without_an_active_deadline_is_not_listed(backend):
    assert _directory(backend).tenants_with_active_deadlines() == []
    backend.repos.recipients.add("email", "a@b.it", tenant_id="solo-destinatari")
    _deadline(backend, "1", "chiuso")
    backend.repos.deadlines.deactivate_all(tenant_id="chiuso")
    assert _directory(backend).tenants_with_active_deadlines() == []


@pytest.mark.offline
def test_a_row_without_a_usable_tenant_is_never_listed_or_given_to_the_default(backend):
    _deadline(backend, "1", "alfa")
    _deadline(backend, "2", "alfa")
    backend.sql("UPDATE deadlines SET tenant_id = ? WHERE id = ?", ("   ", "2"))
    if backend.name == "sqlite":                                 # PostgreSQL does not allow a deadline without one
        _deadline(backend, "3", "alfa")
        backend.sql("UPDATE deadlines SET tenant_id = NULL WHERE id = ?", ("3",))
    assert _directory(backend).tenants_with_active_deadlines() == ["alfa"]
