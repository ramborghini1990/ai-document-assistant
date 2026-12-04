"""The `backend` fixture: every contract test runs on SQLite, and also on PostgreSQL when `TEST_DATABASE_URL` is
set (throw-away schema per test), once with a connection per unit of work and once through the pool (ADR 0006). Without
it the PostgreSQL legs are not collected at all."""
import os
import sqlite3

import pytest

from app.storage.connection import connection
from app.storage.factory import build_sqlite_repositories
from app.storage.schema import ensure_storage_tables
from contract_support import Backend, Clock, refusal_reason, throwaway_schema

LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test
TEST_URL = os.getenv("TEST_DATABASE_URL")

BACKENDS = ["sqlite"] + ([pytest.param(name, marks=pytest.mark.postgres) for name in ("postgres", "postgres-pooled")]
                         if TEST_URL else [])

# the live migration, vector and pool tests need a server for every case: without one they are not collected either
collect_ignore = [] if TEST_URL else ["test_live_migration.py", "test_live_pgvector.py", "test_live_pool.py"]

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

    with throwaway_schema(TEST_URL) as url:
        monkeypatch.setenv("DATABASE_URL", url)
        ensure_postgres_tables()
        try:
            if request.param == "postgres-pooled":
                assert pg_connection.open_pool()
            yield Backend(name=request.param, repos=build_postgres_repositories(clock), clock=clock,
                          connect=pg_connection.raw_connection, placeholder="%s",
                          database_error=(psycopg.DatabaseError,), users_are_tenant_scoped=True,
                          append_only_attacks=_SQLITE_ATTACKS + ("TRUNCATE review_events",),
                          ensure_schema=ensure_postgres_tables)
        finally:
            pg_connection.close_pool()                      # before the throw-away schema is dropped
