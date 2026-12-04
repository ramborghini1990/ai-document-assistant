"""The connection pool against a real server (ADR 0006). Opt-in: only collected with `TEST_DATABASE_URL`; one
throw-away schema per test. The whole contract suite also runs through the pool (`postgres-pooled` in `conftest.py`)."""
import os
import threading
from types import SimpleNamespace

import pytest

from app.storage import pg_connection
from app.storage.errors import DeadlineIdConflict, DocumentIdConflict, NotFound, StorageError
from app.storage.factory import build_postgres_repositories
from app.storage.pg_schema import ensure_postgres_tables
from contract_support import refusal_reason, throwaway_schema
from test_contract_tenancy import CALLS, _seed

TEST_URL = os.getenv("TEST_DATABASE_URL")
LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test

pytestmark = pytest.mark.postgres


@pytest.fixture
def pooled(monkeypatch):
    """`pooled(max_size)` opens the pool on a fresh schema and returns the repositories."""
    reason = refusal_reason(TEST_URL, LIVE_URL)
    if reason:
        pytest.fail(reason)
    with throwaway_schema(TEST_URL) as target:
        monkeypatch.setenv("DATABASE_URL", target.app_url)
        ensure_postgres_tables()

        def _open(max_size: int):
            monkeypatch.setenv("DB_POOL_MIN_SIZE", "1")
            monkeypatch.setenv("DB_POOL_MAX_SIZE", str(max_size))
            monkeypatch.setenv("DB_POOL_TIMEOUT_SECONDS", "10")
            assert pg_connection.open_pool()
            return build_postgres_repositories()

        try:
            yield _open
        finally:
            pg_connection.close_pool()


def _backend_pid() -> int:
    with pg_connection.connection() as db:
        row = db.execute("SELECT pg_backend_pid() AS pid").fetchone()
    assert row is not None
    return int(row["pid"])


def test_the_pool_reuses_its_connection(pooled):
    pooled(1)
    assert _backend_pid() == _backend_pid()


def test_a_pool_of_one_serves_every_repository_method(pooled):
    """A method that borrowed a second connection while holding one would time out here."""
    repos = pooled(1)
    seed = _seed(SimpleNamespace(repos=repos, user=lambda t: repos.users.create(tenant_id=t)), "a")
    for name, (call, _) in CALLS.items():
        try:
            call(repos, seed, "a")
        except (DocumentIdConflict, DeadlineIdConflict, NotFound):
            pass                                            # a normal answer of the owner's repeated call
        except StorageError as exc:
            pytest.fail(f"{name}: {exc}")


def test_the_pool_recovers_after_the_server_drops_its_connections(pooled):
    repos = pooled(1)
    first = _backend_pid()
    with pg_connection.raw_connection() as conn:
        conn.execute("SELECT pg_terminate_backend(%s)", (first,))
    assert repos.users.create(tenant_id="a")
    assert _backend_pid() != first


def test_concurrent_job_claims_through_the_pool_have_one_winner(pooled):
    repos = pooled(2)                                       # fewer connections than claimers: they must queue
    job = repos.jobs.create("kind", "rev", {}, tenant_id="a").job_id
    barrier = threading.Barrier(8)
    won, failures = [], []

    def claim():
        try:
            barrier.wait(timeout=30)
            won.append(repos.jobs.claim_running(job, tenant_id="a"))
        except BaseException as exc:  # noqa: BLE001 - reported by the assertion below
            failures.append(exc)

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert failures == [] and sorted(won) == [False] * 7 + [True]


def test_an_unreachable_server_stops_the_pool_from_opening(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:s3cret@127.0.0.1:1/none")
    monkeypatch.setenv("DB_POOL_TIMEOUT_SECONDS", "2")
    with pytest.raises(StorageError) as caught:
        pg_connection.open_pool()
    assert "s3cret" not in str(caught.value)
