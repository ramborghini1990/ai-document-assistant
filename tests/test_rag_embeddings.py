"""`get_batch_embeddings` against a scripted client (no network): batching, key rotation and typed failures."""
from typing import Any, List

import pytest

from app.rag import embeddings
from app.rag.errors import EmbeddingPayloadTooLarge, EmbeddingRateLimited


class FakeAPIError(Exception):
    """The shape of the SDK's `APIError` that the module reads: `code`, `status`, `message` and a text with all three."""

    def __init__(self, code: int, message: str, status: str = "") -> None:
        self.code, self.message, self.status = code, message, status
        super().__init__(f"{code} {status}. {{'error': {{'message': {message!r}}}}}")


class _Embedding:
    def __init__(self, values: List[float]) -> None:
        self.values = values


class _Response:
    def __init__(self, vectors: List[List[float]]) -> None:
        self.embeddings = [_Embedding(v) for v in vectors]


class ScriptedGenai:
    """Stands in for `genai.Client`: `script` is consumed one entry per call; an entry is an exception to raise or a
    callable `(key, contents) -> response`. Without an entry the call answers one vector per text."""

    def __init__(self, script: List[Any] = ()) -> None:
        self.script = list(script)
        self.calls: List[tuple] = []                 # (api key, number of texts)

    def Client(self, api_key: str):                  # noqa: N802 - mirrors the SDK
        owner = self

        class _Models:
            def embed_content(self, model: str, contents: List[str]):
                owner.calls.append((api_key, len(contents)))
                step = owner.script.pop(0) if owner.script else None
                if isinstance(step, Exception):
                    raise step
                if callable(step):
                    return step(api_key, contents)
                return _Response([[float(len(t))] for t in contents])

        return type("_Client", (), {"models": _Models()})()


@pytest.fixture
def genai_fake(monkeypatch):
    fake = ScriptedGenai()
    monkeypatch.setattr(embeddings, "genai", fake)
    monkeypatch.setattr(embeddings, "APIError", FakeAPIError)
    monkeypatch.setattr(embeddings, "get_api_keys", lambda: ["key-a", "key-b"])
    for name in ("EMBED_BATCH_MAX_ITEMS", "EMBED_BATCH_MAX_CHARS"):
        monkeypatch.delenv(name, raising=False)
    return fake


def _error(code: int, message: str, status: str = "") -> FakeAPIError:
    return FakeAPIError(code, message, status)


# ----------------------------------------------------------------------------- characterization of today's behaviour
@pytest.mark.offline
def test_default_splits_into_calls_of_at_most_90_items(genai_fake):
    texts = ["x"] * 200
    vectors = embeddings.get_batch_embeddings(texts)
    assert [n for _, n in genai_fake.calls] == [90, 90, 20] and len(vectors) == 200


@pytest.mark.offline
def test_vectors_come_back_in_input_order(genai_fake):
    texts = ["a", "bb", "ccc", "dddd"]
    assert embeddings.get_batch_embeddings(texts) == [[1.0], [2.0], [3.0], [4.0]]


@pytest.mark.offline
def test_no_texts_make_no_call(genai_fake):
    assert embeddings.get_batch_embeddings([]) == [] and genai_fake.calls == []


@pytest.mark.offline
def test_a_busy_first_key_rotates_to_the_next(genai_fake):
    genai_fake.script = [_error(429, "quota exceeded", "RESOURCE_EXHAUSTED")]
    assert embeddings.get_batch_embeddings(["a"]) == [[1.0]]
    assert [k for k, _ in genai_fake.calls] == ["key-a", "key-b"]


@pytest.mark.offline
def test_another_api_error_is_a_plain_runtime_error_without_rotation(genai_fake):
    genai_fake.script = [_error(400, "API key not valid. Please pass a valid API key.", "INVALID_ARGUMENT")]
    with pytest.raises(RuntimeError, match="Gemini Batch Embedding API Error") as caught:
        embeddings.get_batch_embeddings(["a"])
    assert not isinstance(caught.value, (EmbeddingRateLimited, EmbeddingPayloadTooLarge))
    assert len(genai_fake.calls) == 1


# ----------------------------------------------------------------------------- the new rules
@pytest.mark.offline
def test_every_key_rate_limited_raises_the_typed_error(genai_fake):
    genai_fake.script = [_error(429, "quota exceeded", "RESOURCE_EXHAUSTED"),
                         _error(429, "quota exceeded", "RESOURCE_EXHAUSTED")]
    with pytest.raises(EmbeddingRateLimited, match="All API keys rate-limited"):
        embeddings.get_batch_embeddings(["a"])


@pytest.mark.offline
def test_a_single_rate_limited_key_raises_the_typed_error(genai_fake, monkeypatch):
    monkeypatch.setattr(embeddings, "get_api_keys", lambda: ["only"])
    genai_fake.script = [_error(503, "The model is overloaded", "UNAVAILABLE")]
    with pytest.raises(EmbeddingRateLimited):
        embeddings.get_batch_embeddings(["a"])


@pytest.mark.offline
def test_the_wait_asked_by_the_service_is_carried_and_never_invented(genai_fake, monkeypatch):
    monkeypatch.setattr(embeddings, "get_api_keys", lambda: ["only"])
    genai_fake.script = [_error(429, "Resource exhausted. Please retry in 34.5s.", "RESOURCE_EXHAUSTED")]
    with pytest.raises(EmbeddingRateLimited) as asked:
        embeddings.get_batch_embeddings(["a"])
    assert asked.value.retry_after_seconds == 34.5
    genai_fake.script = [_error(429, "quota exceeded", "RESOURCE_EXHAUSTED")]
    with pytest.raises(EmbeddingRateLimited) as silent:
        embeddings.get_batch_embeddings(["a"])
    assert silent.value.retry_after_seconds is None


@pytest.mark.offline
def test_413_is_payload_too_large_and_does_not_rotate_keys(genai_fake):
    genai_fake.script = [_error(413, "Request entity too large")]
    with pytest.raises(EmbeddingPayloadTooLarge):
        embeddings.get_batch_embeddings(["a"])
    assert len(genai_fake.calls) == 1


@pytest.mark.offline
def test_a_400_that_names_a_size_limit_is_payload_too_large(genai_fake):
    genai_fake.script = [_error(400, "Request payload size exceeds the limit", "INVALID_ARGUMENT")]
    with pytest.raises(EmbeddingPayloadTooLarge):
        embeddings.get_batch_embeddings(["a"])


@pytest.mark.offline
def test_a_400_without_a_size_hint_is_not_payload_too_large(genai_fake):
    genai_fake.script = [_error(400, "Invalid value at 'requests[0].model'", "INVALID_ARGUMENT")]
    with pytest.raises(RuntimeError) as caught:
        embeddings.get_batch_embeddings(["a"])
    assert not isinstance(caught.value, EmbeddingPayloadTooLarge)


@pytest.mark.offline
def test_a_short_response_raises_instead_of_misaligning_vectors(genai_fake):
    genai_fake.script = [lambda key, contents: _Response([[1.0]] * (len(contents) - 1))]
    with pytest.raises(RuntimeError, match="returned 2 vectors for 3 texts"):
        embeddings.get_batch_embeddings(["a", "b", "c"])


@pytest.mark.offline
def test_the_char_limit_splits_calls_without_cutting_a_text(genai_fake, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_CHARS", "10")
    texts = ["x" * 6, "y" * 6, "z" * 30]
    vectors = embeddings.get_batch_embeddings(texts)
    assert [n for _, n in genai_fake.calls] == [1, 1, 1] and vectors == [[6.0], [6.0], [30.0]]


@pytest.mark.offline
def test_the_provider_never_sleeps(genai_fake, monkeypatch):
    import time
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("a provider call must not sleep"))
    genai_fake.script = [_error(429, "quota exceeded", "RESOURCE_EXHAUSTED")]
    assert embeddings.get_batch_embeddings(["a"]) == [[1.0]]
