"""Characterization tests for app.extraction.calculators (pinned before the strict-typing refactor)."""
import pytest

from app.extraction.calculators import compute_expiry_date, compute_value
from app.extraction.registry import ComputedDef, ExpiryRule


def _c(op, inputs, scale=1.0, decimals=2):
    return ComputedDef(name="x", op=op, inputs=inputs, scale=scale, decimals=decimals)


def test_ratio_applies_scale_and_rounding():
    assert compute_value(_c("ratio", ["a", "b"], scale=100.0, decimals=1), {"a": 1.0, "b": 3.0}) == 33.3


def test_ratio_zero_numerator_is_valid():
    assert compute_value(_c("ratio", ["a", "b"]), {"a": 0.0, "b": 5.0}) == 0.0


def test_sum_diff_product_apply_scale():
    nums = {"a": 10.5, "b": 2.0, "c": 3.0}
    assert compute_value(_c("sum", ["a", "b", "c"], scale=2.0), nums) == 31.0
    assert compute_value(_c("diff", ["a", "b"], scale=2.0), nums) == 17.0
    assert compute_value(_c("product", ["a", "b", "c"], scale=0.5), nums) == 31.5


def test_diff_can_be_negative():
    assert compute_value(_c("diff", ["a", "b"]), {"a": 1.0, "b": 4.0}) == -3.0


@pytest.mark.parametrize("op", ["ratio", "sum", "diff", "product"])
def test_missing_input_returns_none(op):
    assert compute_value(_c(op, ["a", "b"]), {"a": 1.0}) is None
    assert compute_value(_c(op, ["a", "b"]), {"a": 1.0, "b": None}) is None


@pytest.mark.parametrize("den", [0.0, -1.0])
def test_ratio_non_positive_denominator_returns_none(den):
    assert compute_value(_c("ratio", ["a", "b"]), {"a": 5.0, "b": den}) is None


def test_ratio_negative_numerator_returns_none():
    assert compute_value(_c("ratio", ["a", "b"]), {"a": -1.0, "b": 5.0}) is None


def test_unsupported_op_raises():
    with pytest.raises(ValueError, match="Unsupported op"):
        compute_value(_c("median", ["a", "b"]), {"a": 1.0, "b": 2.0})


def test_missing_input_wins_over_unsupported_op():
    # inputs are checked first: an incomplete record never reaches the op dispatch
    assert compute_value(_c("median", ["a", "b"]), {"a": 1.0}) is None


RULES = [
    ExpiryRule(id="r5", keywords=["primo soccorso"], months=36, priority=1),
    ExpiryRule(id="r5b", keywords=["primo soccorso"], months=60, priority=1),
    ExpiryRule(id="gen", keywords=["formazione generale"], months=None, priority=0),
]


def test_expiry_ambiguous_same_priority_different_months_is_none():
    res = compute_expiry_date("2024-01-10", "Corso primo soccorso", RULES)
    assert res.iso_date is None and res.reason == "ambiguous"


def test_expiry_rule_without_months_means_no_expiry():
    res = compute_expiry_date("2024-01-10", "Formazione generale", RULES)
    assert res.iso_date is None and res.reason == "no_expiry" and res.rule_id == "gen"


@pytest.mark.parametrize("issue", [None, "", "31/02/2024", "2024-02-31"])
def test_expiry_without_valid_base_date_is_none(issue):
    res = compute_expiry_date(issue, "primo soccorso", RULES)
    assert res.iso_date is None and res.reason == "no_base_date"


def test_expiry_no_matching_rule_and_no_default_is_none():
    res = compute_expiry_date("2024-01-10", "testo qualunque", RULES)
    assert res.iso_date is None and res.reason == "no_rule"


def test_expiry_default_months_applies_when_no_rule_hits():
    res = compute_expiry_date("2024-01-10", "testo qualunque", RULES, default_months=12)
    assert res.iso_date == "2025-01-10" and res.rule_id == "default" and res.months == 12
