"""Injectable clock so audit timestamps are testable. Timestamps are always UTC, ISO-8601, with an offset."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

Clock = Callable[[], datetime]


def system_clock() -> datetime:
    return datetime.now(timezone.utc)


def format_timestamp(moment: datetime) -> str:
    """UTC ISO-8601 string. A naive datetime is rejected: the timezone is never guessed."""
    if not isinstance(moment, datetime) or moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")
