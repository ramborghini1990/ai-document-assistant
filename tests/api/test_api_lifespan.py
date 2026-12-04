"""Startup and shutdown of the API process (ADR 0006): the connection pool is opened after the schema, and closed after
the background jobs. No server: the bootstrap calls are recorded."""
import pytest
from fastapi.testclient import TestClient

import api.main
from api.main import create_app

URL = "postgresql://app@db.invalid:5432/app"


@pytest.fixture
def calls(monkeypatch):
    recorded = []
    monkeypatch.setattr(api.main, "ensure_schema", lambda: recorded.append("schema"))
    monkeypatch.setattr(api.main, "open_database_pool", lambda: recorded.append("open"))
    monkeypatch.setattr(api.main, "shutdown_context", lambda context: recorded.append(("shutdown", context)))
    return recorded


@pytest.mark.offline
def test_lifespan_opens_and_closes_the_pool(calls, base_ctx):
    with TestClient(create_app(lambda: base_ctx)) as client:
        assert client.get("/health/ready").status_code == 200
        assert calls == ["schema", "open"]
    assert calls == ["schema", "open", ("shutdown", base_ctx)]


@pytest.mark.offline
def test_shutdown_builds_no_context_that_was_never_used(calls):
    def factory():
        raise AssertionError("a context was built only to shut it down")

    with TestClient(create_app(factory)):
        pass
    assert calls == ["schema", "open", ("shutdown", None)]


@pytest.mark.offline
def test_a_second_start_builds_a_new_context(calls, base_ctx):
    built = []
    app = create_app(lambda: built.append(1) or base_ctx)
    for _ in range(2):
        with TestClient(app) as client:
            client.get("/health/ready")
    assert built == [1, 1]                                  # a context whose job queue was stopped is not reused


@pytest.mark.offline
def test_a_bad_pool_setting_stops_startup(monkeypatch, jwt_mode):          # PostgreSQL needs jwt mode (ADR 0009)
    monkeypatch.setattr(api.main, "ensure_schema", lambda: None)
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "tanti")
    with pytest.raises(ValueError, match="DB_POOL_MAX_SIZE"):
        with TestClient(create_app(lambda: pytest.fail("served a request"))):
            pass
