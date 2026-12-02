"""Small input checks shared by the repositories. They reject; they never repair or guess."""
from __future__ import annotations


def require_text(owner: str, name: str, value: object) -> str:
    """A non-blank `str`, returned unchanged (no stripping, no coercion)."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{owner}.{name} must be a non-empty string")
    return value
