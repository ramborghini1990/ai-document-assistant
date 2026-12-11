"""Who is calling and what they may do (ADR 0009). Pure stdlib, like the rest of `app/domain`.

Verifying a token is not done here: this module only turns the claims of an already verified token into a `Principal`,
and holds the role matrix. Nothing is coerced or guessed: a missing or malformed claim rejects the caller.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import FrozenSet, Mapping, Optional

TENANT_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
#: `X-Reviewer-ID` in header mode (ADR 0002).
REVIEWER_PATTERN = re.compile(r"[A-Za-z0-9._@:-]{1,128}")
#: The identity claim of a verified token. Wider than the header, for subjects such as `auth0|abc`. A leading `=`, `+`
#: or `@` is refused: it would read as a formula if the audit trail were pasted into a spreadsheet. A leading `-` is
#: allowed because base64url subjects can start with it; an exporter that ever prints this id must escape it.
SUBJECT_PATTERN = re.compile(r"(?![=+@])[A-Za-z0-9._@:|+=/-]{1,128}")


class Role(str, Enum):
    ADMIN = "admin"
    RSGA = "rsga"
    AUDITOR = "auditor"
    VIEWER = "viewer"


class Permission(str, Enum):
    READ = "read"
    REPORTS_EXPORT = "reports.export"
    AUDIT_READ = "audit.read"
    CHAT_USE = "chat.use"
    ALERTS_READ = "alerts.read"
    DOCUMENTS_WRITE = "documents.write"
    DOCUMENTS_DELETE = "documents.delete"
    EXTRACTION_RUN = "extraction.run"
    REVIEW_WRITE = "review.write"
    RECIPIENTS_MANAGE = "recipients.manage"
    ALERTS_SEND = "alerts.send"
    DEADLINES_CLEAR = "deadlines.clear"
    PROFILE_WRITE = "profile.write"
    PRIVACY_MANAGE = "privacy.manage"


_VIEWER = frozenset({Permission.READ, Permission.REPORTS_EXPORT})
_AUDITOR = _VIEWER | {Permission.AUDIT_READ, Permission.CHAT_USE, Permission.ALERTS_READ}
_RSGA = _AUDITOR | {Permission.DOCUMENTS_WRITE, Permission.DOCUMENTS_DELETE, Permission.EXTRACTION_RUN,
                    Permission.REVIEW_WRITE, Permission.RECIPIENTS_MANAGE, Permission.ALERTS_SEND}

ROLE_PERMISSIONS: Mapping[Role, FrozenSet[Permission]] = MappingProxyType({
    Role.ADMIN: frozenset(Permission),
    Role.RSGA: _RSGA,
    Role.AUDITOR: _AUDITOR,
    Role.VIEWER: _VIEWER,
})


class ClaimsRejected(Exception):
    """A verified token whose claims do not identify a caller. The message names the claim, never its value."""


@dataclass(frozen=True)
class Principal:
    """The caller of one request. `tenant_id=None` happens only in header mode and means the configured default tenant;
    a blank `reviewer_id` likewise (a header-mode request without `X-Reviewer-ID`)."""

    tenant_id: Optional[str]
    user_id: str
    reviewer_id: str
    roles: FrozenSet[Role]

    def can(self, permission: Permission) -> bool:
        return any(permission in ROLE_PERMISSIONS[role] for role in self.roles)


@dataclass(frozen=True)
class ClaimMapping:
    """Which claims name the tenant, the caller and the roles. Exactly one tenant source: `tenant_claim`, or
    `static_tenant_id` for a single-company identity provider that issues no tenant claim."""

    tenant_claim: Optional[str]
    static_tenant_id: Optional[str]
    user_claim: str
    role_claim: str

    def __post_init__(self) -> None:
        if (self.tenant_claim is None) == (self.static_tenant_id is None):
            raise ValueError("exactly one of tenant_claim and static_tenant_id must be set")
        if self.static_tenant_id is not None and not TENANT_PATTERN.fullmatch(self.static_tenant_id):
            raise ValueError("the static tenant id must be 1-64 characters from A-Z a-z 0-9 . _ -")
        for name in (self.tenant_claim, self.user_claim, self.role_claim):
            if name is not None and not name.strip():
                raise ValueError("a claim name must not be blank")


def _claim(claims: Mapping[str, object], name: str) -> object:
    """The claim called `name`; when there is none, `name` read as a dotted path (`realm_access.roles`)."""
    if name in claims:
        return claims[name]
    value: object = claims
    for part in name.split("."):
        if not isinstance(value, Mapping) or part not in value:
            raise ClaimsRejected(f"claim {name!r} is missing")
        value = value[part]
    return value


def _identifier(claims: Mapping[str, object], name: str, pattern: "re.Pattern[str]") -> str:
    value = _claim(claims, name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ClaimsRejected(f"claim {name!r} is not a usable identifier")
    return value


def _roles(claims: Mapping[str, object], name: str) -> FrozenSet[Role]:
    """One role string or a list of them. Strings that are not one of the four roles (identity providers add their own)
    grant nothing; a token with none of the four is rejected."""
    value = _claim(claims, name)
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        raise ClaimsRejected(f"claim {name!r} must be a string or a list of strings")
    known = {role.value: role for role in Role}
    found = frozenset(known[item] for item in items if item in known)
    if not found:
        raise ClaimsRejected(f"claim {name!r} holds no recognised role")
    return found


def principal_from_claims(claims: Mapping[str, object], mapping: ClaimMapping) -> Principal:
    """`user_id` and `reviewer_id` are the same claim: a job stores one requester and runs as both (ADR 0003)."""
    if mapping.tenant_claim is None:
        tenant = mapping.static_tenant_id
    else:
        tenant = _identifier(claims, mapping.tenant_claim, TENANT_PATTERN)
    who = _identifier(claims, mapping.user_claim, SUBJECT_PATTERN)
    return Principal(tenant_id=tenant, user_id=who, reviewer_id=who, roles=_roles(claims, mapping.role_claim))
