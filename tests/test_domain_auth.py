"""Roles, permissions and the claim-to-principal mapping (ADR 0009). Pure: no token, no key, no I/O."""
import ast
import sys
from pathlib import Path

import pytest

from app.domain.auth import ROLE_PERMISSIONS, ClaimMapping, ClaimsRejected, Permission, Principal, Role
from app.domain.auth import principal_from_claims

MAPPING = ClaimMapping(tenant_claim="tenant_id", static_tenant_id=None, user_claim="sub", role_claim="role")
CLAIMS = {"sub": "ana", "tenant_id": "acme", "role": "rsga"}

EVERYONE = {Role.ADMIN, Role.RSGA, Role.AUDITOR, Role.VIEWER}
NOT_VIEWER = {Role.ADMIN, Role.RSGA, Role.AUDITOR}
WRITERS = {Role.ADMIN, Role.RSGA}
ADMIN_ONLY = {Role.ADMIN}

MATRIX = {
    "read": EVERYONE,
    "reports.export": EVERYONE,
    "audit.read": NOT_VIEWER,
    "chat.use": NOT_VIEWER,
    "alerts.read": NOT_VIEWER,
    "documents.write": WRITERS,
    "documents.delete": WRITERS,
    "extraction.run": WRITERS,
    "review.write": WRITERS,
    "recipients.manage": WRITERS,
    "alerts.send": WRITERS,
    "deadlines.clear": ADMIN_ONLY,
    "profile.write": ADMIN_ONLY,
    "privacy.manage": ADMIN_ONLY,
}


@pytest.mark.offline
def test_role_matrix_is_exactly_the_documented_one():
    assert {r.value for r in Role} == {"admin", "rsga", "auditor", "viewer"}
    actual = {p.value: {r for r in Role if p in ROLE_PERMISSIONS[r]} for p in Permission}
    assert actual == MATRIX


@pytest.mark.offline
def test_the_role_matrix_cannot_be_changed_at_run_time():
    with pytest.raises(TypeError):
        ROLE_PERMISSIONS[Role.VIEWER] = frozenset(Permission)  # type: ignore[index]


@pytest.mark.offline
def test_user_and_reviewer_come_from_the_same_claim():
    who = principal_from_claims(CLAIMS, MAPPING)
    assert who == Principal(tenant_id="acme", user_id="ana", reviewer_id="ana", roles=frozenset({Role.RSGA}))
    mailed = principal_from_claims({**CLAIMS, "email": "ana@example.org"},
                                   ClaimMapping("tenant_id", None, "email", "role"))
    assert (mailed.user_id, mailed.reviewer_id) == ("ana@example.org", "ana@example.org")


@pytest.mark.offline
@pytest.mark.parametrize("subject", ["auth0|65f0", "a1B2-_x", "-leading-dash", "pairwise/sub+x="])
def test_identity_provider_subject_formats_are_accepted(subject):
    assert principal_from_claims({**CLAIMS, "sub": subject}, MAPPING).reviewer_id == subject


@pytest.mark.offline
@pytest.mark.parametrize("tenant", [None, "", "   ", "absent"])
def test_missing_or_blank_tenant_claim_never_becomes_the_default(tenant):
    claims = {k: v for k, v in CLAIMS.items() if k != "tenant_id"}
    if tenant != "absent":
        claims["tenant_id"] = tenant
    with pytest.raises(ClaimsRejected, match="tenant_id"):
        principal_from_claims(claims, MAPPING)


@pytest.mark.offline
@pytest.mark.parametrize("name,value", [
    ("tenant_id", 7), ("tenant_id", ["acme"]), ("tenant_id", "a b"), ("tenant_id", "x" * 65), ("tenant_id", "t/../x"),
    ("sub", 7), ("sub", ""), ("sub", "bad id"), ("sub", "x" * 129), ("sub", "=cmd"), ("sub", "+1"), ("sub", "@sum"), ("sub", "a\nb"),
    ("role", 1), ("role", ["admin", 1]), ("role", {"admin": True}), ("role", None),
])
def test_non_string_or_malformed_claims_are_rejected_without_coercion(name, value):
    with pytest.raises(ClaimsRejected, match=name):
        principal_from_claims({**CLAIMS, name: value}, MAPPING)


@pytest.mark.offline
def test_a_rejection_never_repeats_the_claim_value():
    with pytest.raises(ClaimsRejected) as caught:
        principal_from_claims({**CLAIMS, "tenant_id": "secret value"}, MAPPING)
    assert "secret" not in str(caught.value)


@pytest.mark.offline
@pytest.mark.parametrize("role", ["Admin", "ADMIN", " admin", "superuser", "admin viewer", "", [], ["offline_access"]])
def test_unrecognised_or_differently_cased_role_grants_nothing(role):
    with pytest.raises(ClaimsRejected, match="role"):
        principal_from_claims({**CLAIMS, "role": role}, MAPPING)


@pytest.mark.offline
def test_several_roles_grant_the_union():
    who = principal_from_claims({**CLAIMS, "role": ["viewer", "auditor", "offline_access"]}, MAPPING)
    assert who.roles == frozenset({Role.VIEWER, Role.AUDITOR})
    assert who.can(Permission.CHAT_USE) and who.can(Permission.READ)
    assert not who.can(Permission.DOCUMENTS_WRITE)


@pytest.mark.offline
def test_nested_role_claim_is_read_by_its_configured_path():
    mapping = ClaimMapping("tenant_id", None, "sub", "realm_access.roles")
    who = principal_from_claims({**CLAIMS, "realm_access": {"roles": ["admin"]}}, mapping)
    assert who.roles == frozenset({Role.ADMIN})
    with pytest.raises(ClaimsRejected):
        principal_from_claims({**CLAIMS, "realm_access": ["admin"]}, mapping)


@pytest.mark.offline
def test_a_literal_claim_name_with_dots_wins_over_the_path():
    mapping = ClaimMapping("tenant_id", None, "sub", "https://example.org/roles")
    who = principal_from_claims({**CLAIMS, "https://example.org/roles": "auditor"}, mapping)
    assert who.roles == frozenset({Role.AUDITOR})


@pytest.mark.offline
def test_static_tenant_is_used_instead_of_a_claim():
    mapping = ClaimMapping(None, "casa", "sub", "role")
    assert principal_from_claims({"sub": "ana", "role": "viewer"}, mapping).tenant_id == "casa"
    assert principal_from_claims({**CLAIMS, "tenant_id": "other"}, mapping).tenant_id == "casa"


@pytest.mark.offline
@pytest.mark.parametrize("claim,static", [(None, None), ("tenant_id", "casa"), ("", None), (None, "  "), (None, "a b")])
def test_a_claim_mapping_needs_exactly_one_valid_tenant_source(claim, static):
    with pytest.raises(ValueError):
        ClaimMapping(claim, static, "sub", "role")


@pytest.mark.offline
def test_domain_auth_imports_only_stdlib():
    path = Path(__file__).resolve().parent.parent / "app" / "domain" / "auth.py"
    roots = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0
            roots.add((node.module or "").split(".")[0])
    assert {r for r in roots if r not in sys.stdlib_module_names} == set()
