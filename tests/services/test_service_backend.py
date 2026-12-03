"""Composition root and user registration under the two storage backends (ADR 0004). No server: the PostgreSQL
pieces are recording doubles."""
import dataclasses

import pytest

from app.services import bootstrap, chat, identity

URL = "postgresql://app:pw@db.invalid:5432/app"


@pytest.fixture
def pg_schema_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap, "ensure_postgres_tables", lambda: calls.append("pg"))
    bootstrap._ensure_postgres_once.cache_clear()
    yield calls
    bootstrap._ensure_postgres_once.cache_clear()


class RecordingUsers:
    def __init__(self):
        self.calls = []

    def create(self, *, tenant_id=None):
        self.calls.append(("create", tenant_id))
        return "new-user"

    def ensure(self, user_id, *, tenant_id=None):
        self.calls.append(("ensure", user_id, tenant_id))


def _with_users(ctx, users):
    return dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, users=users))


@pytest.mark.offline
def test_without_database_url_only_the_sqlite_schema_is_ensured(pg_schema_calls):
    bootstrap.ensure_schema()
    assert pg_schema_calls == []


@pytest.mark.offline
def test_with_database_url_the_pg_schema_is_ensured_once_per_process(monkeypatch, pg_schema_calls):
    legacy = []
    monkeypatch.setattr(bootstrap, "ensure_storage_tables", lambda: pytest.fail("SQLite storage tables in PG mode"))
    monkeypatch.setattr(bootstrap, "ensure_alert_tables", lambda: legacy.append("alerts"))
    monkeypatch.setenv("DATABASE_URL", URL)
    bootstrap.ensure_schema()
    bootstrap.ensure_schema()                                      # the UI calls this on every rerun
    assert pg_schema_calls == ["pg"] and legacy == ["alerts", "alerts"]    # recipients and alert log stay on SQLite


@pytest.mark.offline
def test_a_failed_pg_schema_setup_is_tried_again(monkeypatch, pg_schema_calls):
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("server not up yet")

    monkeypatch.setattr(bootstrap, "ensure_postgres_tables", flaky)
    monkeypatch.setenv("DATABASE_URL", URL)
    with pytest.raises(OSError):
        bootstrap.ensure_schema()
    bootstrap.ensure_schema()
    assert len(attempts) == 2


@pytest.mark.offline
@pytest.mark.parametrize("url,prefix", [(None, "Sqlite"), (URL, "Postgres")])
def test_the_default_context_uses_the_selected_backend(monkeypatch, url, prefix):
    if url:
        monkeypatch.setenv("DATABASE_URL", url)
    context = bootstrap.build_default_context()
    for field in dataclasses.fields(context.repos):
        assert type(getattr(context.repos, field.name)).__name__.startswith(prefix), field.name


@pytest.mark.offline
def test_a_context_without_jobs_ignores_the_job_backend(monkeypatch):
    monkeypatch.setenv("JOB_BACKEND", "celery")                    # the alerts CLI must not need a broker
    monkeypatch.setattr(bootstrap, "build_job_queue", lambda *a: pytest.fail("a job queue was built"))
    assert bootstrap.build_default_context(with_jobs=False).jobs is None


@pytest.mark.offline
def test_a_caller_supplied_user_is_registered_in_the_callers_tenant(ctx):
    users = RecordingUsers()
    scoped = dataclasses.replace(_with_users(ctx, users), tenant_id="tenant-b")
    identity.ensure_user(scoped, "reviewer@azienda")
    assert users.calls == [("ensure", "reviewer@azienda", "tenant-b")]


@pytest.mark.offline
def test_a_new_session_user_comes_from_the_user_directory(ctx):
    users = RecordingUsers()
    user_id, conversation_id = chat.start_session(_with_users(ctx, users))
    assert user_id == "new-user" and conversation_id and users.calls == [("create", None)]
