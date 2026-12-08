"""Alert delivery (ADR 0012): the identity of one message to one recipient, and the states its delivery goes through.

Shared by the dispatcher and the storage layer, which may not import each other.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Mapping, Tuple


@dataclass(frozen=True, order=True)
class AlertKey:
    """One alert to one recipient. `threshold_days` is negative when overdue. The order of keys is the order every
    writer locks them in."""

    deadline_id: str
    due_date: str
    threshold_days: int
    channel: str
    recipient: str


class DeliveryState(str, Enum):
    """`pending -> sending -> sent | failed | unknown`. A `failed` delivery is tried again. `unknown` is a claim that
    never reported back: the message may have gone out, so it is never sent again."""

    PENDING = "pending"
    SENDING = "sending"          # claimed: only the holder of the claim may send
    SENT = "sent"
    FAILED = "failed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class OutboxClaim:
    """What one claim got. Only `claimed` may be sent, and its outcome is recorded under `token`."""

    token: str
    claimed: Tuple[AlertKey, ...]
    refused: Mapping[AlertKey, DeliveryState]      # the other keys asked for, and what holds each
    abandoned: Tuple[AlertKey, ...] = ()           # refused keys this call turned into `unknown`
