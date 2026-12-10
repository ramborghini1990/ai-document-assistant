"""Per-IP and per-caller rate limiting of the API (ADR 0019). Offline: `TestClient`, real SQLite on `isolated_database`, and a
clock the test moves by hand (`api.ratelimit._clock`), so no test sleeps."""
import pytest
from fastapi.testclient import TestClient

import api.ratelimit as ratelimit
from api.main import create_app
from api.ratelimit import (DEFAULT_PER_CALLER, DEFAULT_PER_IP, RateLimiter, RateLimitSettings, TokenBuckets,
                           client_key, rate_limit_settings)
from auth_support import bearer
from api_support import REVIEWER

ROUTE = "/v1/catalog/routes"          # a cheap authenticated read


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(ratelimit, "_clock", fake)
    return fake


@pytest.fixture
def limits(monkeypatch):
    """`limits(ip=3, caller=2, enabled="true")` sets the three variables; a value of `None` leaves it unset."""

    def _set(ip=None, caller=None, enabled=None):
        for name, value in (("API_RATE_LIMIT_PER_IP_PER_MINUTE", ip), ("API_RATE_LIMIT_PER_CALLER_PER_MINUTE", caller),
                            ("API_RATE_LIMIT_ENABLED", enabled)):
            if value is None:
                monkeypatch.delenv(name, raising=False)
            else:
                monkeypatch.setenv(name, str(value))

    return _set


def make_client(base_ctx, host: str = "203.0.113.9") -> TestClient:
    return TestClient(create_app(lambda: base_ctx), raise_server_exceptions=False, client=(host, 4000))


# ----------------------------------------------------------------------------- settings
@pytest.mark.offline
def test_defaults_are_on_with_600_per_ip_and_300_per_caller(limits):
    limits()
    assert rate_limit_settings() == RateLimitSettings(enabled=True, per_ip=600, per_caller=300)
    assert (DEFAULT_PER_IP, DEFAULT_PER_CALLER) == (600, 300)


@pytest.mark.offline
@pytest.mark.parametrize("name", ["API_RATE_LIMIT_PER_IP_PER_MINUTE", "API_RATE_LIMIT_PER_CALLER_PER_MINUTE"])
@pytest.mark.parametrize("value", ["", "  ", "0", "-3", "ten", "1.5"])
def test_a_blank_zero_negative_or_non_numeric_limit_is_a_configuration_error(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        rate_limit_settings()


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "no", "0", "FALSE ", "off"])
def test_only_an_explicit_true_or_false_is_accepted_as_the_switch(monkeypatch, value):
    monkeypatch.setenv("API_RATE_LIMIT_ENABLED", value)
    with pytest.raises(ValueError, match="API_RATE_LIMIT_ENABLED"):
        rate_limit_settings()


@pytest.mark.offline
def test_limiting_is_off_only_with_an_explicit_false(limits, base_ctx, clock):
    limits(ip=1, caller=1, enabled="false")
    client = make_client(base_ctx)
    assert [client.get(ROUTE).status_code for _ in range(5)] == [200] * 5


@pytest.mark.offline
@pytest.mark.parametrize("name, value", [("API_RATE_LIMIT_PER_IP_PER_MINUTE", ""), ("API_RATE_LIMIT_PER_CALLER_PER_MINUTE", "0"),
                                         ("API_RATE_LIMIT_ENABLED", "maybe")])
def test_a_bad_setting_stops_startup(monkeypatch, base_ctx, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        with TestClient(create_app(lambda: base_ctx)):
            pass


# ----------------------------------------------------------------------------- the buckets
@pytest.mark.offline
def test_bucket_allows_the_limit_then_refills_with_the_injected_clock():
    now = [0.0]
    buckets = TokenBuckets(per_minute=6, clock=lambda: now[0])
    assert [buckets.take("k") for _ in range(6)] == [0] * 6
    assert buckets.take("k") == 10                      # 6 per minute = one token every 10 seconds
    now[0] += 4
    assert buckets.take("k") == 6                       # a refused attempt takes nothing: 4 s of 10 s have passed
    now[0] += 6
    assert buckets.take("k") == 0
    assert buckets.take("k") == 10
    now[0] += 600
    assert [buckets.take("k") for _ in range(6)] == [0] * 6          # never more than a full bucket after a long idle


@pytest.mark.offline
def test_buckets_of_different_keys_do_not_share_tokens():
    buckets = TokenBuckets(per_minute=1, clock=lambda: 0.0)
    assert buckets.take("a") == 0 and buckets.take("b") == 0
    assert buckets.take("a") > 0


@pytest.mark.offline
def test_idle_buckets_are_evicted_and_the_table_is_bounded():
    now = [0.0]
    buckets = TokenBuckets(per_minute=60, clock=lambda: now[0], max_keys=100)
    for i in range(100):
        buckets.take(f"k{i}")
    now[0] += 61                                        # all of them are full again: nothing to remember
    buckets.take("fresh")
    assert len(buckets) == 1
    for i in range(1000):                               # an attacker rotating keys cannot grow the table
        buckets.take(f"spray{i}")
    assert len(buckets) <= 100


@pytest.mark.offline
@pytest.mark.parametrize("host, expected", [
    ("203.0.113.9", "203.0.113.9"),
    ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
    ("2001:db8:1:2:1111:2222:3333:4444", "2001:db8:1:2::/64"),
    ("::ffff:203.0.113.9", "203.0.113.9"),
    ("testclient", "testclient"),
    (None, "-"),
])
def test_client_key_groups_an_ipv6_client_by_its_64_bit_prefix(host, expected):
    assert client_key(host) == expected


@pytest.mark.offline
def test_a_disabled_limiter_never_refuses():
    limiter = RateLimiter(RateLimitSettings(enabled=False, per_ip=1, per_caller=1))
    assert [limiter.check_ip("1.2.3.4") for _ in range(5)] == [0] * 5
    assert [limiter.check_caller("t", "u") for _ in range(5)] == [0] * 5


# ----------------------------------------------------------------------------- per IP (middleware)
@pytest.mark.offline
def test_ip_limit_answers_429_with_the_error_envelope_and_retry_after(limits, base_ctx, clock):
    limits(ip=2, caller=100)
    client = make_client(base_ctx)
    assert [client.get(ROUTE).status_code for _ in range(2)] == [200, 200]
    res = client.get(ROUTE)
    assert res.status_code == 429
    assert res.headers["Retry-After"] == "30"            # 2 per minute: one token every 30 seconds
    assert res.json() == {"error": {"code": "rate_limited", "message": res.json()["error"]["message"],
                                    "details": {"scope": "ip", "retry_after_seconds": 30}}}
    clock.advance(30)
    assert client.get(ROUTE).status_code == 200


@pytest.mark.offline
def test_each_client_address_has_its_own_ip_bucket(limits, base_ctx, clock):
    limits(ip=1, caller=100)
    first, second = make_client(base_ctx, "203.0.113.1"), make_client(base_ctx, "203.0.113.2")
    assert first.get(ROUTE).status_code == 200
    assert first.get(ROUTE).status_code == 429
    assert second.get(ROUTE).status_code == 200


@pytest.mark.offline
def test_x_forwarded_for_never_creates_a_new_bucket(limits, base_ctx, clock):
    """The limiter reads the address the server reports for the connection, never a header a client can set. Behind the
    proxy of `docker-compose.tls.yml`, uvicorn replaces that address, and only for the proxy's own address."""
    limits(ip=2, caller=100)
    client = make_client(base_ctx)
    codes = [client.get(ROUTE, headers={"X-Forwarded-For": f"198.51.100.{n}", "X-Real-IP": f"198.51.100.{n}",
                                         "Forwarded": f"for=198.51.100.{n}"}).status_code for n in range(3)]
    assert codes == [200, 200, 429]


@pytest.mark.offline
def test_ip_limit_refuses_an_upload_before_its_body_is_read(limits, base_ctx, clock):
    limits(ip=1, caller=100)
    client = make_client(base_ctx)
    assert client.get("/v1/documents").status_code == 200
    refused = client.post("/v1/documents", files={"file": ("a.pdf", b"contenuto", "application/octet-stream")},
                          headers=REVIEWER)
    assert refused.status_code == 429 and refused.json()["error"]["code"] == "rate_limited"
    clock.advance(60)
    assert client.get("/v1/documents").json() == []         # nothing was stored


@pytest.mark.offline
def test_health_endpoints_are_never_limited_and_spend_nothing(limits, base_ctx, clock):
    """The container healthcheck calls `/health/ready` every few seconds: a limit there would make the API unhealthy."""
    limits(ip=1, caller=1)
    client = make_client(base_ctx)
    assert [client.get(path).status_code for path in ("/health", "/health/ready") * 5] == [200] * 10
    assert client.get(ROUTE).status_code == 200              # the bucket was still full
    assert client.get(ROUTE).status_code == 429
    assert client.get("/health").status_code == 200          # ... and the exempt paths still answer


# ----------------------------------------------------------------------------- per caller (dependency)
def _headers(user: str, tenant: str) -> dict:
    return {"X-Reviewer-ID": user, "X-Tenant-ID": tenant}


@pytest.mark.offline
def test_caller_limit_is_per_tenant_and_user_and_says_so(limits, base_ctx, clock, jwt_mode):
    limits(ip=1000, caller=2)
    client = make_client(base_ctx)
    ana_a = bearer(sub="ana", tenant_id="tenant-a")
    assert [client.get(ROUTE, headers=ana_a).status_code for _ in range(2)] == [200, 200]
    res = client.get(ROUTE, headers=ana_a)
    assert res.status_code == 429 and res.headers["Retry-After"] == "30"
    assert res.json()["error"]["details"] == {"scope": "caller", "retry_after_seconds": 30}
    assert client.get(ROUTE, headers=bearer(sub="bob", tenant_id="tenant-a")).status_code == 200   # another person
    assert client.get(ROUTE, headers=bearer(sub="ana", tenant_id="tenant-b")).status_code == 200   # same id, other company
    clock.advance(30)
    assert client.get(ROUTE, headers=ana_a).status_code == 200


@pytest.mark.offline
def test_caller_limit_works_in_header_mode_too(limits, base_ctx, clock):
    limits(ip=1000, caller=1)
    client = make_client(base_ctx)
    assert client.get(ROUTE, headers=_headers("ana", "tenant-a")).status_code == 200
    assert client.get(ROUTE, headers=_headers("ana", "tenant-a")).status_code == 429
    assert client.get(ROUTE, headers=_headers("ana", "tenant-b")).status_code == 200


@pytest.mark.offline
def test_unauthenticated_requests_only_spend_the_ip_bucket(limits, base_ctx, clock, jwt_mode):
    limits(ip=1000, caller=1)
    client = make_client(base_ctx)
    assert [client.get(ROUTE).status_code for _ in range(5)] == [401] * 5          # never 429: no caller exists yet
    ana = bearer(sub="ana", tenant_id="tenant-a")
    assert client.get(ROUTE, headers=ana).status_code == 200
    assert client.get(ROUTE, headers=ana).status_code == 429


@pytest.mark.offline
def test_a_flood_of_bad_tokens_is_stopped_by_the_ip_limit(limits, base_ctx, clock, jwt_mode):
    limits(ip=3, caller=1000)
    client = make_client(base_ctx)
    assert [client.get(ROUTE, headers={"Authorization": "Bearer nonsense"}).status_code for _ in range(5)] == \
        [401, 401, 401, 429, 429]


@pytest.mark.offline
def test_limits_do_not_change_what_the_caller_may_do(limits, base_ctx, clock, jwt_mode):
    """Rate limiting sits beside RBAC and tenancy: a refusal stays a 403, another company's document stays a 404."""
    limits(ip=1000, caller=1000)
    client = make_client(base_ctx)
    admin_a = bearer(sub="ana", tenant_id="tenant-a", role="admin")
    viewer_a = bearer(sub="vic", tenant_id="tenant-a", role="viewer")
    admin_b = bearer(sub="bea", tenant_id="tenant-b", role="admin")
    upload = client.post("/v1/documents", files={"file": ("a.pdf", b"contenuto", "application/octet-stream")},
                         headers=admin_a)
    assert upload.status_code == 201, upload.text
    document_id = upload.json()["document_id"]
    forbidden = client.put("/v1/profile", json={"company_name": "x"}, headers=viewer_a)
    assert forbidden.status_code == 403 and forbidden.json()["error"]["code"] == "access_denied"
    assert client.get(f"/v1/documents/{document_id}", headers=admin_b).status_code == 404
    assert client.get(f"/v1/documents/{document_id}", headers=admin_a).status_code == 200


@pytest.mark.offline
def test_identity_headers_are_still_refused_in_jwt_mode_under_the_limits(limits, base_ctx, clock, jwt_mode):
    limits(ip=1000, caller=1000)
    res = make_client(base_ctx).get(ROUTE, headers={**bearer(sub="ana", tenant_id="tenant-a"), "X-Tenant-ID": "tenant-b"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "identity_header_not_allowed"


@pytest.mark.offline
def test_the_limiter_is_built_once_per_app_and_survives_requests(limits, base_ctx, clock):
    limits(ip=2, caller=100)
    app = create_app(lambda: base_ctx)
    assert app.state.rate_limiter() is app.state.rate_limiter()
