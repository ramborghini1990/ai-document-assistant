"""Rate limiting of the API (ADR 0019): a limit per client address and a limit per caller.

Two layers, because they know different things:
1. `RateLimitMiddleware` (per IP) runs first, before authentication and before an upload body is read, so a flood of
   requests with bad tokens or large bodies is stopped cheaply. The address is the one the server reports for the
   connection (`scope["client"]`). A header such as `X-Forwarded-For` is never read here: behind the reverse proxy of
   `docker-compose.tls.yml`, uvicorn replaces that address, and only for a connection from the proxy's own address.
2. `limit_caller` (per caller) is a route dependency that runs after `get_principal`: the key is the verified tenant and
   user of the token, never a value the client chose (in header mode, the unauthenticated headers of ADR 0002, so there
   the IP layer is the real protection). It does not change who may do what: permissions and tenancy are decided elsewhere.

Each limit is a token bucket: `N` requests per minute, a burst of up to `N`, refilled continuously. State is in memory of
one process (the compose stack runs one API process); the table of buckets is bounded, so a client that rotates addresses
cannot grow it. `/health` and `/health/ready` are exempt: the container healthcheck must never be refused.

Settings (read when the app starts, so a bad value stops the start): `API_RATE_LIMIT_ENABLED` (`true`, the default, or
`false`), `API_RATE_LIMIT_PER_IP_PER_MINUTE` (600) and `API_RATE_LIMIT_PER_CALLER_PER_MINUTE` (300). A blank, zero or
non-numeric value is a configuration error, never a silent default.
"""
from __future__ import annotations

import ipaddress
import logging
import math
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Dict, FrozenSet, Optional, Tuple

from fastapi import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from api.deps import Caller
from api.errors import ApiError, error_response

logger = logging.getLogger(__name__)

DEFAULT_PER_IP = 600
DEFAULT_PER_CALLER = 300
MAX_BUCKETS = 50_000
EXEMPT_PATHS: FrozenSet[str] = frozenset({"/health", "/health/ready"})
_SLACK = 1e-9                       # float noise in the refill arithmetic must never refuse a request that is due


def _clock() -> float:
    """The time source of the buckets; a test replaces it (the buckets look it up on each call)."""
    return time.monotonic()


@dataclass(frozen=True)
class RateLimitSettings:
    enabled: bool
    per_ip: int
    per_caller: int


def _limit_env(name: str, default: int) -> int:
    value = os.getenv(name)
    if value is None:
        return default
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{name} must be a positive whole number of requests per minute (got {value!r}).") from None
    if number <= 0:
        raise ValueError(f"{name} must be a positive whole number of requests per minute (got {value!r}).")
    return number


def rate_limit_settings() -> RateLimitSettings:
    raw = os.getenv("API_RATE_LIMIT_ENABLED")
    if raw is None or raw == "true":
        enabled = True
    elif raw == "false":
        enabled = False
    else:
        raise ValueError(f"API_RATE_LIMIT_ENABLED must be true or false (got {raw!r}).")
    return RateLimitSettings(enabled=enabled, per_ip=_limit_env("API_RATE_LIMIT_PER_IP_PER_MINUTE", DEFAULT_PER_IP),
                             per_caller=_limit_env("API_RATE_LIMIT_PER_CALLER_PER_MINUTE", DEFAULT_PER_CALLER))


def client_key(host: Optional[str]) -> str:
    """The bucket of a client address. An IPv6 client gets its /64 (a single subscriber holds a whole /64, so rotating
    inside it must not give a new bucket); an IPv4-mapped address is its IPv4 address; anything that is not an address
    (the test client's name, a Unix socket) is used as it is."""
    if host is None:
        return "-"
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)


class TokenBuckets:
    """`per_minute` requests a minute for each key, a burst of `per_minute`. `take` returns 0 when the request may go on, and
    otherwise the whole seconds to wait (a refused attempt takes nothing). At most `max_keys` buckets are kept: first the
    ones that are full again (indistinguishable from a client never seen), then the least recently used."""

    def __init__(self, per_minute: int, clock: Optional[Callable[[], float]] = None, max_keys: int = MAX_BUCKETS) -> None:
        self._capacity = float(per_minute)
        self._rate = per_minute / 60.0                         # tokens per second
        self._clock = clock if clock is not None else (lambda: _clock())
        self._max_keys = max_keys
        self._buckets: "OrderedDict[object, Tuple[float, float]]" = OrderedDict()     # key -> (tokens, stamp)
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._buckets)

    def _refilled(self, tokens: float, stamp: float, now: float) -> float:
        return min(self._capacity, tokens + max(0.0, now - stamp) * self._rate)

    def _make_room(self, now: float) -> None:
        while self._buckets:
            oldest = next(iter(self._buckets))
            tokens, stamp = self._buckets[oldest]
            if self._refilled(tokens, stamp, now) < self._capacity - _SLACK:
                break
            del self._buckets[oldest]
        while len(self._buckets) >= self._max_keys:
            self._buckets.popitem(last=False)

    def take(self, key: object) -> int:
        with self._lock:
            now = self._clock()
            state = self._buckets.get(key)
            if state is None:
                if len(self._buckets) >= self._max_keys:
                    self._make_room(now)
                tokens = self._capacity
            else:
                tokens = self._refilled(state[0], state[1], now)
            if tokens >= 1.0 - _SLACK:
                self._buckets[key] = (max(0.0, tokens - 1.0), now)
                self._buckets.move_to_end(key)
                return 0
            self._buckets[key] = (tokens, now)
            self._buckets.move_to_end(key)
            return max(1, math.ceil((1.0 - tokens) / self._rate - _SLACK))


class RateLimiter:
    """The two sets of buckets. Every `check_*` returns 0 to go on, or the seconds until a retry could succeed."""

    def __init__(self, settings: RateLimitSettings) -> None:
        self.settings = settings
        self._ip = TokenBuckets(settings.per_ip)
        self._caller = TokenBuckets(settings.per_caller)

    def check_ip(self, host: Optional[str]) -> int:
        return self._ip.take(client_key(host)) if self.settings.enabled else 0

    def check_caller(self, tenant_id: Optional[str], user_id: str) -> int:
        return self._caller.take((tenant_id or "", user_id)) if self.settings.enabled else 0


def build_rate_limiter() -> RateLimiter:
    return RateLimiter(rate_limit_settings())


MESSAGE = "Troppe richieste: riprova tra {seconds} secondi."


def _details(scope: str, seconds: int) -> Dict[str, object]:
    return {"scope": scope, "retry_after_seconds": seconds}


class RateLimitMiddleware:
    """Pure ASGI middleware: the per-IP limit, in front of everything else (add it last, so it is the outermost)."""

    def __init__(self, app: ASGIApp, *, limiter: Callable[[], RateLimiter]) -> None:
        self.app = app
        self.limiter = limiter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        client = scope.get("client")
        wait = self.limiter().check_ip(client[0] if client else None)
        if wait:
            logger.info("rate_limited scope=ip method=%s path=%s", scope["method"], scope["path"])
            response = error_response(429, "rate_limited", MESSAGE.format(seconds=wait), _details("ip", wait),
                                      {"Retry-After": str(wait)})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def limit_caller(request: Request, principal: Caller) -> None:
    """Route dependency, listed after `get_principal`: 429 once this tenant's user has used up the minute's requests."""
    limiter: RateLimiter = request.app.state.rate_limiter()
    wait = limiter.check_caller(principal.tenant_id, principal.user_id)
    if wait:
        logger.info("rate_limited scope=caller method=%s path=%s", request.method, request.url.path)
        raise ApiError(429, "rate_limited", MESSAGE.format(seconds=wait), _details("caller", wait),
                       {"Retry-After": str(wait)})

