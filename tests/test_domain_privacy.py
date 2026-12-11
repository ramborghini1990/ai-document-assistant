"""Personal data inventory and the keyed alias (ADR 0020). Pure: no database, no environment."""
import ast
import re
from pathlib import Path

import pytest

from app.domain.privacy import (ALIAS_HEX_LENGTH, ALIAS_PREFIX, INVENTORY, MIN_KEY_BYTES, RETAINED, SubjectKind,
                                Treatment, check_key, subject_alias)

KEY = b"k" * 40
OTHER_KEY = b"o" * 40


@pytest.mark.offline
def test_alias_is_deterministic_per_tenant_kind_and_subject():
    first = subject_alias(KEY, "acme", SubjectKind.USER, "ana")
    assert first == subject_alias(KEY, "acme", SubjectKind.USER, "ana")
    assert re.fullmatch(re.escape(ALIAS_PREFIX) + f"[0-9a-f]{{{ALIAS_HEX_LENGTH}}}", first)


@pytest.mark.offline
def test_alias_differs_across_tenants_kinds_subjects_keys_and_nonces():
    base = subject_alias(KEY, "acme", SubjectKind.USER, "ana")
    others = {
        subject_alias(KEY, "beta", SubjectKind.USER, "ana"),
        subject_alias(KEY, "acme", SubjectKind.RECIPIENT, "ana"),
        subject_alias(KEY, "acme", SubjectKind.USER, "bea"),
        subject_alias(OTHER_KEY, "acme", SubjectKind.USER, "ana"),
        subject_alias(KEY, "acme", SubjectKind.USER, "ana", nonce="1"),
    }
    assert base not in others and len(others) == 5


@pytest.mark.offline
def test_alias_parts_cannot_be_shifted_into_each_other():
    """('ab', 'c') and ('a', 'bc') must not collide: the encoding is length-safe."""
    assert (subject_alias(KEY, "ab", SubjectKind.USER, "c") != subject_alias(KEY, "a", SubjectKind.USER, "bc"))


@pytest.mark.offline
@pytest.mark.parametrize("subject", ["ana@example.org", "auth0|65f0", "Ünïcode", "x" * 128])
def test_alias_reveals_no_subject_text(subject):
    alias = subject_alias(KEY, "acme", SubjectKind.USER, subject)
    assert subject not in alias and "@" not in alias and "|" not in alias


@pytest.mark.offline
@pytest.mark.parametrize("key", [b"", b"short", b"k" * (MIN_KEY_BYTES - 1), "k" * 40, None, 12])
def test_a_short_or_non_bytes_key_is_refused(key):
    with pytest.raises(ValueError, match="erasure key"):
        subject_alias(key, "acme", SubjectKind.USER, "ana")      # type: ignore[arg-type]
    with pytest.raises(ValueError, match="erasure key"):
        check_key(key)


@pytest.mark.offline
@pytest.mark.parametrize("tenant,subject", [("", "ana"), ("  ", "ana"), ("acme", ""), ("acme", "   ")])
def test_a_blank_tenant_or_subject_raises(tenant, subject):
    with pytest.raises(ValueError, match="non-empty"):
        subject_alias(KEY, tenant, SubjectKind.USER, subject)


@pytest.mark.offline
def test_a_string_found_in_content_is_never_a_subject():
    with pytest.raises(ValueError, match="no alias"):
        subject_alias(KEY, "acme", SubjectKind.TEXT, "Mario Rossi")


@pytest.mark.offline
def test_review_events_are_retained_audit_in_every_personal_column():
    treatments = INVENTORY["review_events"]
    for column in ("reviewer_id", "old_json", "new_json", "reason", "record_key"):
        assert treatments[column] is Treatment.RETAIN_AUDIT
    assert not {t for c, t in treatments.items() if c in ("reviewer_id",)} & {
        Treatment.PSEUDONYMIZE, Treatment.DELETE, Treatment.REDACT}


@pytest.mark.offline
def test_the_inventory_names_what_an_erasure_leaves_behind():
    assert {"review_events", "backups", "logs", "model_provider"} == set(RETAINED)


@pytest.mark.offline
def test_the_domain_module_imports_nothing_from_the_application():
    tree = ast.parse((Path(__file__).resolve().parent.parent / "app" / "domain" / "privacy.py").read_text("utf-8"))
    imported = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    imported += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [name for name in imported if name == "app" or name.startswith("app.")]
