import os
import pytest
from app.config import (
    GEMINI_MODEL,
    GEMINI_EMBEDDING_MODEL,
    RAG_CHUNK_SIZE,
    RAG_CHUNK_OVERLAP,
    RAG_TOP_K,
    ALERT_MAX_OVERDUE_DAYS,
    get_auth_mode,
    get_database_url,
    get_db_path,
    get_db_pool_sizes,
    get_db_pool_timeout_seconds,
    get_jwt_settings,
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


# ----------------------------------------------------------------------------- authentication settings (ADR 0009)
AUTH_BASE = {"AUTH_ISSUER": "https://idp.example.test", "AUTH_AUDIENCE": "platform",
             "AUTH_JWKS_URL": "https://idp.example.test/certs"}


def _auth_env(monkeypatch, **settings):
    for name, value in {**AUTH_BASE, **settings}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.offline
def test_auth_mode_defaults_to_jwt(monkeypatch):
    monkeypatch.delenv("AUTH_MODE", raising=False)
    assert get_auth_mode() == "jwt"
    monkeypatch.setenv("AUTH_MODE", "headers")
    assert get_auth_mode() == "headers"


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "  ", "none", "off", "disabled", "JWT", "headers "])
def test_unknown_auth_mode_is_an_error(monkeypatch, value):
    monkeypatch.setenv("AUTH_MODE", value)
    with pytest.raises(ValueError, match="AUTH_MODE"):
        get_auth_mode()


@pytest.mark.offline
def test_jwt_settings_defaults(monkeypatch):
    _auth_env(monkeypatch)
    found = get_jwt_settings()
    assert (found.issuer, found.audience, found.jwks_url) == tuple(AUTH_BASE.values())
    assert found.public_key_file is None and found.algorithms == ("RS256",) and found.leeway_seconds == 30
    assert (found.tenant_claim, found.static_tenant_id, found.user_claim, found.role_claim) \
        == ("tenant_id", None, "sub", "role")


@pytest.mark.offline
def test_jwt_settings_overrides(monkeypatch, tmp_path):
    _auth_env(monkeypatch, AUTH_JWKS_URL=None, AUTH_PUBLIC_KEY_FILE=str(tmp_path / "k.pem"),
              AUTH_ALGORITHMS="RS256, ES256", AUTH_STATIC_TENANT_ID="casa", AUTH_USER_CLAIM="email",
              AUTH_ROLE_CLAIM="realm_access.roles", AUTH_LEEWAY_SECONDS="0")
    found = get_jwt_settings()
    assert found.public_key_file == tmp_path / "k.pem" and found.jwks_url is None
    assert found.algorithms == ("RS256", "ES256") and found.leeway_seconds == 0
    assert (found.tenant_claim, found.static_tenant_id) == (None, "casa")
    assert (found.user_claim, found.role_claim) == ("email", "realm_access.roles")


@pytest.mark.offline
@pytest.mark.parametrize("changes,named", [
    ({"AUTH_ISSUER": None}, "AUTH_ISSUER"), ({"AUTH_AUDIENCE": None}, "AUTH_AUDIENCE"),
    ({"AUTH_ISSUER": " "}, "AUTH_ISSUER"), ({"AUTH_JWKS_URL": None}, "AUTH_JWKS_URL"),
    ({"AUTH_PUBLIC_KEY_FILE": "k.pem"}, "AUTH_PUBLIC_KEY_FILE"), ({"AUTH_PUBLIC_KEY_FILE": ""}, "AUTH_PUBLIC_KEY_FILE"),
    ({"AUTH_ALGORITHMS": ""}, "AUTH_ALGORITHMS"), ({"AUTH_ALGORITHMS": "RS256,"}, "AUTH_ALGORITHMS"),
    ({"AUTH_TENANT_CLAIM": ""}, "AUTH_TENANT_CLAIM"), ({"AUTH_STATIC_TENANT_ID": ""}, "AUTH_STATIC_TENANT_ID"),
    ({"AUTH_STATIC_TENANT_ID": "casa", "AUTH_TENANT_CLAIM": "tid"}, "AUTH_STATIC_TENANT_ID"),
    ({"AUTH_USER_CLAIM": " "}, "AUTH_USER_CLAIM"), ({"AUTH_ROLE_CLAIM": ""}, "AUTH_ROLE_CLAIM"),
    ({"AUTH_LEEWAY_SECONDS": "-1"}, "AUTH_LEEWAY_SECONDS"), ({"AUTH_LEEWAY_SECONDS": "3600"}, "AUTH_LEEWAY_SECONDS"),
    ({"AUTH_LEEWAY_SECONDS": "dieci"}, "AUTH_LEEWAY_SECONDS"),
])
def test_blank_or_inconsistent_auth_setting_is_an_error_never_a_fallback(monkeypatch, changes, named):
    _auth_env(monkeypatch, **changes)
    with pytest.raises(ValueError, match=named):
        get_jwt_settings()


# ----------------------------------------------------------------------------- large-document scaling (ADR 0015)
@pytest.mark.offline
def test_large_document_defaults(monkeypatch):
    from app.config import get_embed_batch_settings, get_rag_context_settings
    for name in ("EMBED_BATCH_MAX_ITEMS", "EMBED_BATCH_MAX_CHARS", "EMBED_RATE_LIMIT_ATTEMPTS",
                 "EMBED_RATE_LIMIT_MAX_WAIT_SECONDS", "RAG_CONTEXT_MAX_CHARS", "RAG_STRUCTURED_SHARE_PERCENT",
                 "RAG_LARGE_DOC_CHUNKS", "RAG_LARGE_TOP_K"):
        monkeypatch.delenv(name, raising=False)
    embed, rag = get_embed_batch_settings(), get_rag_context_settings()
    assert (embed.max_items, embed.max_chars, embed.rate_limit_attempts, embed.rate_limit_max_wait_seconds) == (
        90, 100_000, 5, 300)
    assert (rag.max_chars, rag.structured_share_percent, rag.large_doc_chunks, rag.large_top_k) == (24_000, 40, 300, 12)
    assert embed.max_items * RAG_CHUNK_SIZE <= embed.max_chars        # a full default batch is not split by the char limit


@pytest.mark.offline
@pytest.mark.parametrize("name, getter", [
    ("EMBED_BATCH_MAX_ITEMS", "get_embed_batch_settings"), ("EMBED_BATCH_MAX_CHARS", "get_embed_batch_settings"),
    ("EMBED_RATE_LIMIT_ATTEMPTS", "get_embed_batch_settings"),
    ("EMBED_RATE_LIMIT_MAX_WAIT_SECONDS", "get_embed_batch_settings"),
    ("RAG_CONTEXT_MAX_CHARS", "get_rag_context_settings"), ("RAG_STRUCTURED_SHARE_PERCENT", "get_rag_context_settings"),
    ("RAG_LARGE_DOC_CHUNKS", "get_rag_context_settings"), ("RAG_LARGE_TOP_K", "get_rag_context_settings")])
@pytest.mark.parametrize("value", ["", "  ", "0", "-3", "abc", "1.5"])
def test_blank_zero_or_non_numeric_limits_are_configuration_errors(monkeypatch, name, getter, value):
    import app.config as config
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        getattr(config, getter)()


@pytest.mark.offline
def test_the_context_budget_must_leave_both_shares_usable(monkeypatch):
    from app.config import (RAG_CONTEXT_HEADER_ALLOWANCE, RAG_CONTEXT_NOTE_ALLOWANCE, RAG_STRUCTURED_MIN_CHARS,
                            get_rag_context_settings)
    monkeypatch.setenv("RAG_STRUCTURED_SHARE_PERCENT", "40")
    smallest = -(-(RAG_CHUNK_SIZE + RAG_CONTEXT_HEADER_ALLOWANCE + RAG_CONTEXT_NOTE_ALLOWANCE) * 100 // 60)
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", str(smallest))
    assert get_rag_context_settings().max_chars == smallest
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", str(smallest - 10))
    with pytest.raises(ValueError, match="RAG_CONTEXT_MAX_CHARS"):
        get_rag_context_settings()
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", "100000")
    monkeypatch.setenv("RAG_STRUCTURED_SHARE_PERCENT", "91")
    with pytest.raises(ValueError, match="RAG_STRUCTURED_SHARE_PERCENT"):
        get_rag_context_settings()
    monkeypatch.setenv("RAG_STRUCTURED_SHARE_PERCENT", "10")            # 10% of 3000 is under the structured minimum
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", str(RAG_STRUCTURED_MIN_CHARS * 10 - 10))
    with pytest.raises(ValueError, match="RAG_CONTEXT_MAX_CHARS"):
        get_rag_context_settings()
