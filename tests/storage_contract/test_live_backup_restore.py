"""Back up, wipe, restore and verify against a real PostgreSQL server (ADR 0019). Opt-in: only collected with
`TEST_DATABASE_URL` (a `pgvector/pgvector:pg16` server whose role may create databases and roles), and it needs `pg_dump`,
`pg_restore` and `psql`: on the host, or inside the server's container when `TEST_PG_DOCKER_CONTAINER` names it. Every
database and role it makes is its own and is dropped afterwards; the data is seeded for two tenants through the repositories."""
import os
import uuid
from types import SimpleNamespace
from urllib.parse import urlsplit, urlunsplit

import pytest

from app.storage import backup, pg_backup, pg_connection, pg_schema
from app.storage.backup import BackupError
from app.storage.factory import build_postgres_repositories
from app.storage.pg_backup import Launcher, PgTools, parse_url
from app.storage.pg_vectors import PostgresChunkStore
from contract_support import refusal_reason, with_credentials
from test_contract_tenancy import _seed, _snapshot

TEST_URL = os.getenv("TEST_DATABASE_URL")
LIVE_URL = os.getenv("DATABASE_URL")                 # read at import: the autouse fixture removes it for each test
CONTAINER = os.getenv("TEST_PG_DOCKER_CONTAINER")

pytestmark = pytest.mark.postgres

TENANTS = ("a", "b")


def with_database(url: str, name: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/" + name, parts.query, parts.fragment))


def launcher() -> Launcher:
    return Launcher(docker_container=CONTAINER)


@pytest.fixture
def server(monkeypatch):
    """A scratch database holding the schema as the application creates it, owned by a restricted role, with two tenants."""
    reason = refusal_reason(TEST_URL, LIVE_URL)
    if reason:
        pytest.fail(reason)
    import psycopg
    from psycopg import sql

    suffix = uuid.uuid4().hex[:12]
    name, role, password = f"bk_src_{suffix}", f"bk_app_{suffix}", uuid.uuid4().hex
    created = [name]
    with psycopg.connect(TEST_URL, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD {}")
                      .format(sql.Identifier(role), sql.Literal(password)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    with psycopg.connect(with_database(TEST_URL, name), autocommit=True) as admin:
        admin.execute("CREATE EXTENSION IF NOT EXISTS vector")                 # the application role may not (10-app-role.sh)
        admin.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(role)))

    def app_url(database: str) -> str:
        return with_credentials(with_database(TEST_URL, database), role, password)

    monkeypatch.setenv("DATABASE_URL", app_url(name))
    pg_schema.ensure_postgres_tables()
    repos = build_postgres_repositories()
    seeded = {}
    for tenant in TENANTS:
        seeded[tenant] = _seed(SimpleNamespace(repos=repos, user=lambda t: repos.users.create(tenant_id=t)), tenant)
        PostgresChunkStore().save([{"document_id": seeded[tenant].doc, "page_number": 1, "text": "testo"}], [[1.0, 0.0]],
                                  model="m", tenant_id=tenant)

    def drop(database: str) -> None:
        pg_connection.close_pool()
        with psycopg.connect(TEST_URL, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(database)))

    found = SimpleNamespace(
        name=name, role=role, app_url=app_url, repos=repos, seeded=seeded, drop=drop, created=created,
        facade=SimpleNamespace(repos=repos),
        tools=lambda database=None, url=None: PgTools(parse_url(url or with_database(TEST_URL, database or name)), launcher()))
    found.snapshot = lambda: {t: _snapshot(found.facade, seeded[t], t) for t in TENANTS}
    found.chunks = lambda: {t: PostgresChunkStore().count(seeded[t].doc, model="m", tenant_id=t) for t in TENANTS}
    try:
        yield found
    finally:
        pg_connection.close_pool()
        for database in found.created:
            drop(database)
        with psycopg.connect(TEST_URL, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


def _as_application_role(url: str, statement: str, tenant=None):
    """One transaction of the application role, bound to `tenant` or to none; returns the first column of every row."""
    import psycopg

    with psycopg.connect(url) as conn:
        if tenant is not None:
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", (tenant,))
        return [row[0] for row in conn.execute(statement).fetchall()]


def test_round_trip_keeps_every_row_of_both_tenants_and_row_level_security(server, tmp_path):
    import psycopg

    before, chunks = server.snapshot(), server.chunks()
    assert all(chunks.values())
    archive = tmp_path / "backups" / "pg.tar.gz"
    info = pg_backup.backup_postgres(archive, server.tools())
    assert info.kind == "postgres" and backup.verify_archive(archive, "postgres").files == 1

    server.drop(server.name)                                              # wipe: the whole database is gone
    with pytest.raises(psycopg.OperationalError):
        _as_application_role(server.app_url(server.name), "SELECT 1")

    maintenance = server.tools(database=urlsplit(TEST_URL).path.lstrip("/"))      # the URL's own database exists
    pg_backup.restore_postgres(archive, maintenance, target_database=server.name, create_target=True, replace=False)

    assert server.snapshot() == before                                      # every table of every tenant, as it was
    assert server.chunks() == chunks
    nearest = PostgresChunkStore().search([1.0, 0.0], [server.seeded["a"].doc], 1, model="m", tenant_id="a")
    assert [hit.document_id for hit in nearest] == [server.seeded["a"].doc]
    assert pg_backup.verify_row_security(maintenance, server.name) == []

    url = server.app_url(server.name)
    assert _as_application_role(url, "SELECT count(*) FROM documents") == [0]                    # no tenant bound: nothing
    assert _as_application_role(url, "SELECT count(*) FROM documents", tenant="a") == [1]
    assert _as_application_role(url, "SELECT count(*) FROM documents WHERE tenant_id = 'b'", tenant="a") == [0]
    with pytest.raises(psycopg.DatabaseError):                              # the append-only trigger came back too
        _as_application_role(url, "UPDATE review_events SET reviewer_id = 'x' RETURNING 1", tenant="a")


def test_a_rehearsal_restore_into_a_new_database_leaves_the_source_as_it_was(server, tmp_path, monkeypatch):
    before = server.snapshot()
    archive = tmp_path / "pg.tar.gz"
    pg_backup.backup_postgres(archive, server.tools())
    copy = f"bk_copy_{uuid.uuid4().hex[:12]}"
    server.created.append(copy)
    pg_backup.restore_postgres(archive, server.tools(), target_database=copy, create_target=True, replace=False)
    assert pg_backup.verify_row_security(server.tools(), copy) == []
    assert server.snapshot() == before                                      # the source database was not touched
    monkeypatch.setenv("DATABASE_URL", server.app_url(copy))
    assert server.snapshot() == before                                      # and the copy holds the same data


def test_restoring_over_a_database_that_holds_tables_needs_replace_and_then_changes_nothing(server, tmp_path):
    before = server.snapshot()
    archive = tmp_path / "pg.tar.gz"
    pg_backup.backup_postgres(archive, server.tools())
    with pytest.raises(BackupError, match="--replace"):
        pg_backup.restore_postgres(archive, server.tools(), target_database=server.name, create_target=False, replace=False)
    assert server.snapshot() == before
    pg_backup.restore_postgres(archive, server.tools(), target_database=server.name, create_target=False, replace=True)
    assert server.snapshot() == before
    assert pg_backup.verify_row_security(server.tools(), server.name) == []


def test_a_failed_restore_leaves_an_existing_database_exactly_as_it_was(server, tmp_path):
    """One transaction, stopped at the first error: a dump that cannot be applied changes nothing. Here `--clean` cannot drop
    `documents`, because something else depends on it."""
    import psycopg

    archive = tmp_path / "pg.tar.gz"
    pg_backup.backup_postgres(archive, server.tools())
    with psycopg.connect(with_database(TEST_URL, server.name), autocommit=True) as admin:
        admin.execute("CREATE VIEW intruder AS SELECT id FROM documents")
    before = server.snapshot()
    with pytest.raises(BackupError, match="pg_restore failed"):
        pg_backup.restore_postgres(archive, server.tools(), target_database=server.name, create_target=False, replace=True)
    assert server.snapshot() == before
    with psycopg.connect(with_database(TEST_URL, server.name)) as admin:
        assert admin.execute("SELECT count(*) FROM intruder").fetchone() == (2,)       # still there, still readable


def test_the_application_role_cannot_take_a_backup(server, tmp_path):
    """Its dump would show only what its policies show. It is refused before anything is written."""
    tools = server.tools(url=server.app_url(server.name))
    with pytest.raises(BackupError, match="row-level security"):
        pg_backup.backup_postgres(tmp_path / "b.tar.gz", tools)
    assert not (tmp_path / "b.tar.gz").exists()
