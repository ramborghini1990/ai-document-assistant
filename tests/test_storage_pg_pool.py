"""The PostgreSQL connection pool (ADR 0006), offline: a double stands in for `psycopg_pool.ConnectionPool` and for the
driver. Real pool behaviour against a server is in `tests/storage_contract/test_live_pool.py` (`TEST_DATABASE_URL`)."""
import dataclasses
import logging
import subprocess
import sys
from pathlib import Path

import pytest

from app.storage import pg_connection
from app.storage.errors import StorageError

ROOT = Path(__file__).resolve().parent.parent
URL = "postgresql://app:s3cr%40t@db.invalid:5432/app"


class FakeConnection:
    def __init__(self):
        self.log = []
        self.isolation_level = None
        self.fail_rollback = False

    def commit(self):
        self.log.append("commit")

    def rollback(self):
        if self.fail_rollback:
            raise OSError("connection already lost")
        self.log.append("rollback")

    def close(self):
        self.log.append("close")


class FakePool:
    made: list = []
    open_error = None
    getconn_error = None

    def __init__(self, conninfo, **options):
        self.conninfo, self.options = conninfo, options
        self.opened, self.closed = [], 0
        self.lent, self.returned = [], []
        FakePool.made.append(self)

    @staticmethod
    def check_connection(conn):
        pass

    def open(self, wait=False, timeout=30.0):
        if FakePool.open_error is not None:
            raise FakePool.open_error
        self.opened.append((wait, timeout))

    def getconn(self):
        if FakePool.getconn_error is not None:
            raise FakePool.getconn_error
        conn = FakeConnection()
        self.lent.append(conn)
        return conn

    def putconn(self, conn):
        self.returned.append((conn, list(conn.log)))

    def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def no_pool_left_behind(monkeypatch):
    for name in ("DB_POOL_MIN_SIZE", "DB_POOL_MAX_SIZE", "DB_POOL_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    pg_connection.close_pool()
    yield
    pg_connection.close_pool()


@pytest.fixture
def direct(monkeypatch):
    """The connections made without a pool."""
    import psycopg
    made = []

    def connect(url, **options):
        made.append(FakeConnection())
        return made[-1]

    monkeypatch.setattr(psycopg, "connect", connect)
    return made


@pytest.fixture
def pool_class(monkeypatch):
    import psycopg_pool
    monkeypatch.setattr(FakePool, "made", [])
    monkeypatch.setattr(FakePool, "open_error", None)
    monkeypatch.setattr(FakePool, "getconn_error", None)
    monkeypatch.setattr(psycopg_pool, "ConnectionPool", FakePool)
    monkeypatch.setenv("DATABASE_URL", URL)
    return FakePool


@pytest.mark.offline
def test_without_an_open_pool_connection_opens_and_closes_directly(direct, pool_class):
    with pg_connection.connection():
        pass
    assert direct[0].log == ["commit", "close"] and pool_class.made == []


@pytest.mark.offline
def test_open_pool_in_sqlite_mode_does_nothing_and_loads_no_pool_library():
    code = ("import os, sys; import app.config; os.environ.pop('DATABASE_URL', None); "
            "from app.storage import pg_connection; assert pg_connection.open_pool() is False; "
            "assert 'psycopg_pool' not in sys.modules and 'psycopg' not in sys.modules")
    subprocess.run([sys.executable, "-c", code], cwd=ROOT, check=True, capture_output=True)


@pytest.mark.offline
def test_open_pool_passes_sizes_timeout_row_factory_and_isolation(pool_class, monkeypatch):
    import psycopg
    from psycopg.rows import dict_row
    monkeypatch.setenv("DB_POOL_MIN_SIZE", "2")
    monkeypatch.setenv("DB_POOL_MAX_SIZE", "5")
    monkeypatch.setenv("DB_POOL_TIMEOUT_SECONDS", "3")
    assert pg_connection.open_pool() is True
    (pool,) = pool_class.made
    assert pool.conninfo == URL and pool.opened == [(True, 3)]                # waits: a bad server stops the start
    assert (pool.options["min_size"], pool.options["max_size"], pool.options["timeout"]) == (2, 5, 3)
    assert pool.options["open"] is False and pool.options["check"] == FakePool.check_connection
    assert pool.options["kwargs"] == {"row_factory": dict_row,
                                      "connect_timeout": pg_connection.CONNECT_TIMEOUT_SECONDS}
    conn = FakeConnection()
    pool.options["configure"](conn)
    assert conn.isolation_level == psycopg.IsolationLevel.READ_COMMITTED and conn.log == []


@pytest.mark.offline
def test_opening_twice_builds_one_pool(pool_class):
    assert pg_connection.open_pool() and pg_connection.open_pool()
    assert len(pool_class.made) == 1


@pytest.mark.offline
def test_a_pooled_connection_commits_and_is_returned(pool_class, direct):
    pg_connection.open_pool()
    with pg_connection.connection():
        pass
    ((conn, log_at_return),) = pool_class.made[0].returned
    assert log_at_return == ["commit"] and conn.log == ["commit"] and direct == []


@pytest.mark.offline
def test_a_pooled_connection_rolls_back_and_is_returned_on_error(pool_class):
    pg_connection.open_pool()
    with pytest.raises(KeyError):
        with pg_connection.connection():
            raise KeyError("boom")
    ((_, log_at_return),) = pool_class.made[0].returned
    assert log_at_return == ["rollback"]


@pytest.mark.offline
def test_a_failed_rollback_discards_the_connection_and_keeps_the_original_error(pool_class):
    pg_connection.open_pool()
    with pytest.raises(KeyError):
        with pg_connection.connection():
            pool_class.made[0].lent[0].fail_rollback = True
            raise KeyError("boom")
    ((_, log_at_return),) = pool_class.made[0].returned
    assert log_at_return == ["close"]                       # closed first, so the pool replaces it


@pytest.mark.offline
def test_a_failed_pool_open_is_a_redacted_error_and_leaves_no_pool(pool_class, direct):
    import psycopg
    pool_class.open_error = psycopg.OperationalError(f"failed for {URL} (password s3cr@t)")
    with pytest.raises(StorageError) as caught:
        pg_connection.open_pool()
    assert "s3cr" not in str(caught.value) and caught.value.__suppress_context__
    assert pool_class.made[0].closed == 1
    with pg_connection.connection():
        pass
    assert len(direct) == 1                                  # no half-open pool is kept


@pytest.mark.offline
def test_a_pool_timeout_is_an_error_and_never_connects_directly(pool_class, direct):
    from psycopg_pool import PoolTimeout
    pg_connection.open_pool()
    pool_class.getconn_error = PoolTimeout(f"no connection after 10 sec for {URL}")
    with pytest.raises(StorageError, match="pool") as caught:
        with pg_connection.connection():
            pytest.fail("a connection was handed out")
    assert "s3cr" not in str(caught.value) and direct == [] and pool_class.made[0].returned == []


@pytest.mark.offline
@pytest.mark.parametrize("changed", ["postgresql://app@other.invalid/app", None])
def test_a_changed_database_url_is_refused_by_the_open_pool(pool_class, direct, monkeypatch, changed):
    pg_connection.open_pool()
    if changed is None:
        monkeypatch.delenv("DATABASE_URL")
    else:
        monkeypatch.setenv("DATABASE_URL", changed)
    with pytest.raises(StorageError, match="DATABASE_URL"):
        with pg_connection.connection():
            pytest.fail("served from the old pool")
    assert pool_class.made[0].lent == [] and direct == []
    if changed is not None:
        with pytest.raises(StorageError, match="DATABASE_URL"):
            pg_connection.open_pool()


@pytest.mark.offline
def test_a_pool_from_another_process_is_never_used(pool_class, direct, monkeypatch):
    pg_connection.open_pool()
    inherited = pool_class.made[0]
    monkeypatch.setattr(pg_connection, "_state", dataclasses.replace(pg_connection._state, pid=-1))
    with pytest.raises(StorageError, match="process"):
        with pg_connection.connection():
            pytest.fail("a socket of the parent process was used")
    assert pg_connection.open_pool() is True and len(pool_class.made) == 2
    assert inherited.lent == [] and inherited.closed == 0 and direct == []      # closing it would hit the parent


@pytest.mark.offline
def test_close_pool_is_idempotent_and_restores_direct_mode(pool_class, direct):
    pg_connection.open_pool()
    pg_connection.close_pool()
    pg_connection.close_pool()
    assert pool_class.made[0].closed == 1
    with pg_connection.connection():
        pass
    assert len(direct) == 1


@pytest.mark.offline
def test_raw_connection_never_borrows_from_the_pool(pool_class, direct):
    pg_connection.open_pool()
    with pg_connection.raw_connection():
        pass
    assert direct[0].log == ["commit", "close"] and pool_class.made[0].lent == []


@pytest.mark.offline
def test_pool_library_logs_never_expose_the_password(pool_class, caplog):
    library = logging.getLogger("psycopg.pool")
    before = list(library.filters)
    pg_connection.open_pool()
    with caplog.at_level("WARNING", logger="psycopg.pool"):
        library.warning("error connecting to %s: %s", URL, "password s3cr@t rejected")
    assert "error connecting" in caplog.text and "s3cr" not in caplog.text
    pg_connection.close_pool()
    assert library.filters == before
