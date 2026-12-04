"""ProfileRepository on every backend: one profile per tenant, stored as given (ADR 0007)."""
import pytest


@pytest.mark.offline
def test_a_never_saved_profile_is_none(backend):
    assert backend.repos.profiles.get(tenant_id="a") is None


@pytest.mark.offline
def test_save_replaces_only_this_tenants_profile(backend):
    profiles = backend.repos.profiles
    profiles.save("Alfa", "IT1", tenant_id="a")
    other = profiles.save("Beta", tenant_id="b")
    backend.clock.advance(60)
    stored = profiles.save("Alfa Due", tenant_id="a")
    assert profiles.get(tenant_id="a") == stored and (stored.company_name, stored.vat_number) == ("Alfa Due", "")
    assert profiles.get(tenant_id="b") == other and stored.updated_at > other.updated_at


@pytest.mark.offline
def test_profile_values_are_stored_as_given(backend):
    stored = backend.repos.profiles.save("  Spazi  ", " 1 ", "via\nuno", "", "È Rossi", tenant_id="a")
    assert (stored.company_name, stored.vat_number, stored.address, stored.rsga_name, stored.technical_director) == (
        "  Spazi  ", " 1 ", "via\nuno", "", "È Rossi")
    assert stored.tenant_id == "a" and stored.updated_at == "2026-12-03T10:00:00.000000+00:00"


@pytest.mark.offline
@pytest.mark.parametrize("bad", [None, 5, b"x"])
def test_a_non_text_profile_value_writes_nothing(backend, bad):
    with pytest.raises(ValueError, match="vat_number"):
        backend.repos.profiles.save("Alfa", bad, tenant_id="a")
    assert backend.repos.profiles.get(tenant_id="a") is None
