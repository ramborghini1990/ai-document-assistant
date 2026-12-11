"""The quota vocabulary (`app.domain.quota`) and its configuration (`get_model_quota_limits`, ADR 0021)."""
import json
from datetime import date

import pytest

from app.config import get_model_quota_limits
from app.domain.quota import QuotaKind, QuotaLimits, QuotaUsage, parse_kinds, period_of

ENV = ("MODEL_QUOTA_EXTRACTION_MONTHLY", "MODEL_QUOTA_EMBEDDING_MONTHLY", "MODEL_QUOTA_ANSWER_MONTHLY",
       "MODEL_QUOTA_TENANT_OVERRIDES")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


# ----------------------------------------------------------------------------- domain
@pytest.mark.offline
def test_the_kinds_are_the_three_metered_operations():
    assert {k.value for k in QuotaKind} == {"extraction", "embedding", "answer"}


@pytest.mark.offline
@pytest.mark.parametrize("day,period", [(date(2026, 12, 31), "2026-12"), (date(2027, 1, 1), "2027-01"),
                                        (date(2026, 2, 28), "2026-02")])
def test_the_period_is_the_calendar_month(day, period):
    assert period_of(day) == period


@pytest.mark.offline
def test_no_limits_means_unlimited_and_not_enforced():
    limits = QuotaLimits()
    assert limits.limit_for("a", QuotaKind.ANSWER) is None and not limits.enforced


@pytest.mark.offline
def test_a_tenant_override_beats_the_default_per_kind_and_null_lifts_it():
    limits = QuotaLimits(defaults={QuotaKind.ANSWER: 10, QuotaKind.EXTRACTION: 5},
                         overrides={"vip": {QuotaKind.ANSWER: None}, "small": {QuotaKind.ANSWER: 1}})
    assert limits.limit_for("other", QuotaKind.ANSWER) == 10
    assert limits.limit_for("small", QuotaKind.ANSWER) == 1
    assert limits.limit_for("vip", QuotaKind.ANSWER) is None                 # lifted for this tenant only
    assert limits.limit_for("vip", QuotaKind.EXTRACTION) == 5                # another kind keeps the default
    assert limits.enforced


@pytest.mark.offline
def test_remaining_never_goes_below_zero_and_is_none_when_unlimited():
    assert QuotaUsage(QuotaKind.ANSWER, "2026-12", 7, 5).remaining == 0
    assert QuotaUsage(QuotaKind.ANSWER, "2026-12", 2, 5).remaining == 3
    assert QuotaUsage(QuotaKind.ANSWER, "2026-12", 2, None).remaining is None


@pytest.mark.offline
@pytest.mark.parametrize("bad", [{"nope": 1}, {"answer": -1}, {"answer": True}, {"answer": 1.5}, {"answer": "3"}])
def test_parse_kinds_rejects_unknown_kinds_and_bad_limits(bad):
    with pytest.raises(ValueError, match="here"):
        parse_kinds(bad, "here")


# ----------------------------------------------------------------------------- configuration
@pytest.mark.offline
def test_nothing_set_is_unlimited():
    assert get_model_quota_limits() == QuotaLimits()


@pytest.mark.offline
def test_defaults_are_read_per_kind_and_zero_means_none_allowed(monkeypatch):
    monkeypatch.setenv("MODEL_QUOTA_EXTRACTION_MONTHLY", "120")
    monkeypatch.setenv("MODEL_QUOTA_ANSWER_MONTHLY", "0")
    limits = get_model_quota_limits()
    assert limits.limit_for("t", QuotaKind.EXTRACTION) == 120
    assert limits.limit_for("t", QuotaKind.ANSWER) == 0
    assert limits.limit_for("t", QuotaKind.EMBEDDING) is None


@pytest.mark.offline
@pytest.mark.parametrize("name", ENV[:3])
@pytest.mark.parametrize("bad", ["", "  ", "-1", "ten", "1.5"])
def test_a_blank_or_bad_default_is_a_configuration_error(monkeypatch, name, bad):
    monkeypatch.setenv(name, bad)
    with pytest.raises(ValueError, match=name):
        get_model_quota_limits()


@pytest.mark.offline
def test_overrides_are_read_per_tenant(monkeypatch):
    monkeypatch.setenv("MODEL_QUOTA_ANSWER_MONTHLY", "10")
    monkeypatch.setenv("MODEL_QUOTA_TENANT_OVERRIDES", json.dumps({"acme": {"answer": 50, "embedding": None}}))
    limits = get_model_quota_limits()
    assert limits.limit_for("acme", QuotaKind.ANSWER) == 50
    assert limits.limit_for("acme", QuotaKind.EMBEDDING) is None
    assert limits.limit_for("zeta", QuotaKind.ANSWER) == 10


@pytest.mark.offline
@pytest.mark.parametrize("bad", ["", "{", "[]", '"x"', '{"acme": 5}', '{"acme": {"nope": 1}}', '{"acme": {"answer": -2}}',
                                 '{"  ": {"answer": 1}}'])
def test_malformed_overrides_are_a_configuration_error_never_unlimited(monkeypatch, bad):
    monkeypatch.setenv("MODEL_QUOTA_TENANT_OVERRIDES", bad)
    with pytest.raises(ValueError, match="MODEL_QUOTA_TENANT_OVERRIDES"):
        get_model_quota_limits()
