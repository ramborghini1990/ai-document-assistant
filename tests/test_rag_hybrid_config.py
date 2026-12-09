"""`get_rag_retrieval_settings` (ADR 0017): hybrid by default, `dense` as the escape hatch, nothing else accepted."""
import pytest

from app.config import get_rag_retrieval_settings


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for name in ("RAG_RETRIEVAL_MODE", "RAG_RRF_K", "RAG_HYBRID_POOL"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.offline
def test_mode_defaults_to_hybrid_with_k_60_and_a_pool_of_20():
    settings = get_rag_retrieval_settings()
    assert (settings.mode, settings.rrf_k, settings.pool, settings.hybrid) == ("hybrid", 60, 20, True)


@pytest.mark.offline
@pytest.mark.parametrize("value, mode", [("dense", "dense"), ("DENSE", "dense"), (" hybrid ", "hybrid")])
def test_the_mode_is_read_on_every_call_and_ignores_case_and_blanks(monkeypatch, value, mode):
    monkeypatch.setenv("RAG_RETRIEVAL_MODE", value)
    assert get_rag_retrieval_settings().mode == mode
    assert get_rag_retrieval_settings().hybrid is (mode == "hybrid")


@pytest.mark.offline
@pytest.mark.parametrize("value", ["", "  ", "lexical", "bm25", "hybrid,dense"])
def test_an_unknown_or_blank_mode_is_a_configuration_error(monkeypatch, value):
    monkeypatch.setenv("RAG_RETRIEVAL_MODE", value)
    with pytest.raises(ValueError, match="RAG_RETRIEVAL_MODE"):
        get_rag_retrieval_settings()


@pytest.mark.offline
@pytest.mark.parametrize("name", ["RAG_RRF_K", "RAG_HYBRID_POOL"])
@pytest.mark.parametrize("value", ["0", "-3", "abc", "", "1.5"])
def test_rrf_k_and_pool_are_whole_numbers_of_at_least_one(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        get_rag_retrieval_settings()


@pytest.mark.offline
def test_valid_overrides_are_applied(monkeypatch):
    monkeypatch.setenv("RAG_RRF_K", "10")
    monkeypatch.setenv("RAG_HYBRID_POOL", "50")
    settings = get_rag_retrieval_settings()
    assert (settings.rrf_k, settings.pool) == (10, 50)


@pytest.mark.offline
def test_the_pool_is_capped_at_what_the_storage_layer_accepts(monkeypatch):
    from app.rag.hybrid import MAX_POOL
    from app.storage.prepare import MAX_LIST_LIMIT
    assert MAX_POOL == MAX_LIST_LIMIT                      # one number, two layers
    monkeypatch.setenv("RAG_HYBRID_POOL", str(MAX_POOL))
    assert get_rag_retrieval_settings().pool == MAX_POOL
    monkeypatch.setenv("RAG_HYBRID_POOL", str(MAX_POOL + 1))
    with pytest.raises(ValueError, match="RAG_HYBRID_POOL"):
        get_rag_retrieval_settings()
