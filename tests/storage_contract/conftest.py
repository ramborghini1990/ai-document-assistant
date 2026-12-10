"""The `backend` fixture: every contract test runs on SQLite, and also on PostgreSQL when `TEST_DATABASE_URL` is
set (throw-away schema per test), once with a connection per unit of work and once through the pool (ADR 0006). Without
it the PostgreSQL legs are not collected at all. The repositories connect as a restricted role (ADR 0010); the raw SQL
of `Backend.sql` runs as the administrator, so an assertion such as "no row" cannot pass only because a policy hid it."""
import os
import sqlite3
from functools import partial

import pytest

from app.storage.connection import connection
from app.storage.factory import build_sqlite_repositories
from app.storage.schema import ensure_storage_tables
from contract_support import Backend, Clock, admin_connection, refusal_reason, throwaway_schema

LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test
TEST_URL = os.getenv("TEST_DATABASE_URL")

BACKENDS = ["sqlite"] + ([pytest.param(name, marks=pytest.mark.postgres) for name in ("postgres", "postgres-pooled")]
                         if TEST_URL else [])

# the live migration, vector, pool, row-security and concurrency tests need a server for every case: without one they are
# not collected either
collect_ignore = [] if TEST_URL else ["test_live_migration.py", "test_live_pgvector.py", "test_live_pool.py",
                                      "test_live_rls.py", "test_live_concurrency.py", "test_live_backup_restore.py"]

_SQLITE_ATTACKS = ("UPDATE review_events SET reviewer_id = 'x'", "DELETE FROM review_events")


@pytest.fixture(params=BACKENDS)
def backend(request, monkeypatch):
    clock = Clock()
    if request.param == "sqlite":
        yield Backend(name="sqlite", repos=build_sqlite_repositories(clock), clock=clock, connect=connection,
                      placeholder="?", database_error=(sqlite3.DatabaseError,), users_are_tenant_scoped=False,
                      append_only_attacks=_SQLITE_ATTACKS, ensure_schema=ensure_storage_tables)
        return
    reason = refusal_reason(TEST_URL, LIVE_URL)
    if reason:
        pytest.fail(reason)
    import psycopg

    from app.storage import pg_connection
    from app.storage.factory import build_postgres_repositories
    from app.storage.pg_schema import ensure_postgres_tables

    with throwaway_schema(TEST_URL) as target:
        monkeypatch.setenv("DATABASE_URL", target.app_url)
        ensure_postgres_tables()
        try:
            if request.param == "postgres-pooled":
                assert pg_connection.open_pool()
            yield Backend(name=request.param, repos=build_postgres_repositories(clock), clock=clock,
                          connect=partial(admin_connection, target.admin_url), placeholder="%s",
                          database_error=(psycopg.DatabaseError,), users_are_tenant_scoped=True,
                          append_only_attacks=_SQLITE_ATTACKS + ("TRUNCATE review_events",),
                          ensure_schema=ensure_postgres_tables)
        finally:
            pg_connection.close_pool()                      # before the throw-away schema is dropped
