"""Composition root and user registration under the two storage backends (ADR 0004). No server: the PostgreSQL
pieces are recording doubles."""
import dataclasses
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import bootstrap, chat, identity
from app.services.job_queues import InlineJobQueue
from app.storage import pg_connection

URL = "postgresql://app:pw@db.invalid:5432/app"


@pytest.fixture
def pg_schema_calls(monkeypatch):
    calls = []
    monkeypatch.setattr(bootstrap, "ensure_postgres_tables", lambda: calls.append("pg"))
    bootstrap._ensure_postgres_once.cache_clear()
    yield calls
    bootstrap._ensure_postgres_once.cache_clear()


class RecordingConversations:
    def __init__(self):
        self.calls = []

    def create(self, user_id, *, tenant_id=None):
        self.calls.append((user_id, tenant_id))
        return SimpleNamespace(conversation_id="new-conversation")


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
    for name in ("init_db", "ensure_alert_tables", "ensure_storage_tables"):
        monkeypatch.setattr(bootstrap, name, lambda: pytest.fail("a SQLite table was ensured in PostgreSQL mode"))
    monkeypatch.setenv("DATABASE_URL", URL)
    bootstrap.ensure_schema()
    bootstrap.ensure_schema()                                      # the UI calls this on every rerun
    assert pg_schema_calls == ["pg"]


@pytest.mark.offline
def test_postgres_mode_creates_no_sqlite_file(monkeypatch, pg_schema_calls, tmp_path):
    path = tmp_path / "unused.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(path))
    monkeypatch.setenv("DATABASE_URL", URL)
    bootstrap.ensure_schema()
    assert not path.exists()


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
@pytest.mark.parametrize("url,index", [(None, "ChromaVectorIndex"), (URL, "PgVectorIndex")])
def test_the_default_context_uses_chroma_without_database_url_and_pgvector_with_it(monkeypatch, url, index):
    if url:
        monkeypatch.setenv("DATABASE_URL", url)                    # an unreachable host: nothing may connect yet
    assert type(bootstrap.build_default_context().index).__name__ == index


@pytest.mark.offline
def test_the_pgvector_index_is_named_after_the_embedding_model_and_shares_the_embedder(monkeypatch):
    from app.config import GEMINI_EMBEDDING_MODEL

    monkeypatch.setenv("DATABASE_URL", URL)
    context = bootstrap.build_default_context()
    assert context.index._model == GEMINI_EMBEDDING_MODEL and context.index._embedder is context.embedder


@pytest.mark.offline
@pytest.mark.parametrize("database,chroma,warned", [
    (URL, "http://chroma:8000", True), (URL, "non-valido", True), (URL, None, False),
    (None, "http://chroma:8000", False)])
def test_an_ignored_chroma_url_is_logged(monkeypatch, caplog, database, chroma, warned):
    for name, value in (("DATABASE_URL", database), ("CHROMA_SERVER_URL", chroma)):
        if value:
            monkeypatch.setenv(name, value)
    with caplog.at_level("WARNING", logger="app.services.bootstrap"):
        bootstrap.build_default_context()
    assert any("chroma_server_url_ignored" in r.getMessage() for r in caplog.records) is warned


@pytest.mark.offline
def test_a_context_without_jobs_ignores_the_job_backend(monkeypatch):
    monkeypatch.setenv("JOB_BACKEND", "celery")                    # the alerts CLI must not need a broker
    monkeypatch.setattr(bootstrap, "build_job_queue", lambda *a: pytest.fail("a job queue was built"))
    assert bootstrap.build_default_context(with_jobs=False).jobs is None


# ----------------------------------------------------------------------------- pool lifecycle (ADR 0006)
@pytest.mark.offline
def test_opening_the_database_pool_in_sqlite_mode_does_nothing():
    bootstrap.open_database_pool()
    assert pg_connection._state is None


@pytest.mark.offline
@pytest.mark.parametrize("fail", [False, True])
def test_shutdown_stops_the_job_queue_before_closing_the_pool(ctx, monkeypatch, fail):
    order = []
    queue = InlineJobQueue(lambda: ctx, threaded=True)

    def stop(wait=True):
        order.append(("jobs", wait))
        if fail:
            raise RuntimeError("stuck")

    monkeypatch.setattr(queue, "shutdown", stop)
    monkeypatch.setattr(bootstrap, "close_pool", lambda: order.append(("pool",)))
    context = dataclasses.replace(ctx, jobs=queue)
    if fail:
        with pytest.raises(RuntimeError):
            bootstrap.shutdown_context(context)
    else:
        bootstrap.shutdown_context(context)
    assert order == [("jobs", True), ("pool",)]                    # running jobs finish while they can still write


@pytest.mark.offline
def test_shutdown_without_a_context_still_closes_the_pool(monkeypatch):
    closed = []
    monkeypatch.setattr(bootstrap, "close_pool", lambda: closed.append(1))
    bootstrap.shutdown_context(None)
    assert closed == [1]


@pytest.mark.offline
def test_the_ui_opens_the_pool_before_it_builds_its_context():
    source = (Path(__file__).resolve().parents[2] / "app" / "ui" / "streamlit_app.py").read_text(encoding="utf-8")
    body = source.split("def _base_context()")[1].split("def _ctx()")[0]
    assert body.index("open_database_pool()") < body.index("build_default_context()")


@pytest.mark.offline
def test_a_caller_supplied_user_is_registered_in_the_callers_tenant(ctx):
    users = RecordingUsers()
    scoped = dataclasses.replace(_with_users(ctx, users), tenant_id="tenant-b")
    identity.ensure_user(scoped, "reviewer@azienda")
    assert users.calls == [("ensure", "reviewer@azienda", "tenant-b")]


@pytest.mark.offline
def test_a_new_session_user_comes_from_the_user_directory(ctx):
    users = RecordingUsers()
    conversations = RecordingConversations()
    context = _with_users(ctx, users)
    context = dataclasses.replace(context, repos=dataclasses.replace(context.repos, conversations=conversations))
    assert chat.start_session(context) == ("new-user", "new-conversation")
    assert users.calls == [("create", None)] and conversations.calls == [("new-user", None)]
