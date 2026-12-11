"""`ERASURE_KEY` (ADR 0020): required for any erasure, never defaulted, never echoed."""
import pytest

from app.config import MIN_ERASURE_KEY_BYTES, get_erasure_key
from app.domain.privacy import MIN_KEY_BYTES


@pytest.mark.offline
def test_the_config_minimum_equals_the_domain_minimum():
    assert MIN_ERASURE_KEY_BYTES == MIN_KEY_BYTES


@pytest.mark.offline
def test_an_unset_key_is_none_and_nothing_is_generated(monkeypatch):
    monkeypatch.delenv("ERASURE_KEY", raising=False)
    assert get_erasure_key() is None
    assert get_erasure_key() is None                     # no side effect: still unset, still None


@pytest.mark.offline
def test_a_long_enough_key_is_returned_as_utf8_bytes(monkeypatch):
    monkeypatch.setenv("ERASURE_KEY", "è" * 20)         # 40 bytes in UTF-8
    assert get_erasure_key() == ("è" * 20).encode("utf-8")


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "   ", "short", "x" * (MIN_ERASURE_KEY_BYTES - 1)])
def test_a_blank_or_short_key_is_a_configuration_error_that_never_echoes_it(monkeypatch, value):
    monkeypatch.setenv("ERASURE_KEY", value)
    with pytest.raises(ValueError, match="ERASURE_KEY") as caught:
        get_erasure_key()
    assert value.strip() == "" or value not in str(caught.value)
