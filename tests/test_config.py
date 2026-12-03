import os
import pytest
from app.config import (
    GEMINI_MODEL,
    GEMINI_EMBEDDING_MODEL,
    RAG_CHUNK_SIZE,
    RAG_CHUNK_OVERLAP,
    RAG_TOP_K,
    ALERT_MAX_OVERDUE_DAYS,
    get_database_url,
    get_db_path,
    get_db_pool_sizes,
    get_db_pool_timeout_seconds,
)
from app.rag.chunker import split_text_into_chunks


@pytest.mark.offline
def test_default_config_values():
    assert GEMINI_MODEL == "gemini-3.6-flash"
    assert GEMINI_EMBEDDING_MODEL == "gemini-embedding-001"
    assert RAG_CHUNK_SIZE == 1000
    assert RAG_CHUNK_OVERLAP == 200
    assert RAG_TOP_K == 4
    assert ALERT_MAX_OVERDUE_DAYS == 30


@pytest.mark.offline
def test_dynamic_db_path(monkeypatch):
    monkeypatch.setenv("ASSISTANT_DB_PATH", "custom_test.db")
    assert get_db_path() == "custom_test.db"


@pytest.mark.offline
def test_chunker_uses_config():
    pages = [{"page_number": 1, "text": "A" * 1500}]
    chunks = split_text_into_chunks(pages, "test.pdf")
    assert len(chunks) >= 2

@pytest.mark.offline
def test_database_url_unset_means_sqlite(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert get_database_url() is None


@pytest.mark.offline
@pytest.mark.parametrize("url", ["postgresql://u:p@db:5432/app", "postgres://u@localhost/app"])
def test_database_url_is_returned_unchanged(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)
    assert get_database_url() == url


@pytest.mark.offline
@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_database_url_raises_and_never_falls_back_to_sqlite(monkeypatch, blank):
    monkeypatch.setenv("DATABASE_URL", blank)
    with pytest.raises(ValueError, match="DATABASE_URL"):
        get_database_url()


@pytest.mark.offline
@pytest.mark.parametrize("url", ["sqlite:///assistant.db", "mysql://u:s3cret@h/db", "u:s3cret@h/db",
                                 "host=h password=s3cret"])
def test_unsupported_database_url_raises_without_echoing_it(monkeypatch, url):
    monkeypatch.setenv("DATABASE_URL", url)
    with pytest.raises(ValueError) as caught:
        get_database_url()
    assert "s3cret" not in str(caught.value) and url not in str(caught.value)


@pytest.mark.offline
def test_the_suite_never_sees_a_database_url():
    """The autouse fixture removes it, so a `.env` or shell setting cannot point the tests at a real server."""
    assert "DATABASE_URL" not in os.environ and get_database_url() is None


# ----------------------------------------------------------------------------- connection pool settings (ADR 0006)
POOL_VARIABLES = ("DB_POOL_MIN_SIZE", "DB_POOL_MAX_SIZE", "DB_POOL_TIMEOUT_SECONDS")


@pytest.fixture
def pool_env(monkeypatch):
    for name in POOL_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


@pytest.mark.offline
def test_db_pool_settings_have_defaults(pool_env):
    assert get_db_pool_sizes() == (1, 10) and get_db_pool_timeout_seconds() == 10


@pytest.mark.offline
def test_db_pool_settings_are_read_on_every_call(pool_env):
    pool_env.setenv("DB_POOL_MIN_SIZE", "0")
    pool_env.setenv("DB_POOL_MAX_SIZE", "3")
    pool_env.setenv("DB_POOL_TIMEOUT_SECONDS", "7")
    assert get_db_pool_sizes() == (0, 3) and get_db_pool_timeout_seconds() == 7
    pool_env.setenv("DB_POOL_MAX_SIZE", "4")
    assert get_db_pool_sizes() == (0, 4)


@pytest.mark.offline
@pytest.mark.parametrize("name", POOL_VARIABLES)
@pytest.mark.parametrize("value", ["", "  ", "dieci", "1.5", "-1"])
def test_a_blank_or_non_numeric_pool_setting_raises(pool_env, name, value):
    pool_env.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        get_db_pool_sizes() if name.endswith("SIZE") else get_db_pool_timeout_seconds()


@pytest.mark.offline
def test_a_pool_min_above_max_raises(pool_env):
    pool_env.setenv("DB_POOL_MIN_SIZE", "5")
    pool_env.setenv("DB_POOL_MAX_SIZE", "4")
    with pytest.raises(ValueError, match="DB_POOL_MIN_SIZE"):
        get_db_pool_sizes()


@pytest.mark.offline
@pytest.mark.parametrize("name", ["DB_POOL_MAX_SIZE", "DB_POOL_TIMEOUT_SECONDS"])
def test_a_pool_max_or_timeout_of_zero_raises(pool_env, name):
    pool_env.setenv("DB_POOL_MIN_SIZE", "0")
    pool_env.setenv(name, "0")
    with pytest.raises(ValueError, match=name):
        get_db_pool_sizes() if name.endswith("SIZE") else get_db_pool_timeout_seconds()
