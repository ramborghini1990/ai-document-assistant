import re
from typing import List, Optional
from google import genai
from google.genai.errors import APIError
from app.ai.gemini import get_api_keys
from app.config import GEMINI_EMBEDDING_MODEL, get_embed_batch_settings
from app.rag.batching import plan_batches
from app.rag.errors import EmbeddingPayloadTooLarge, EmbeddingRateLimited

_RATE_LIMIT_TERMS = ("429", "503", "quota", "resource_exhausted")
_SIZE_HINTS = ("too large", "payload size", "exceeds the maximum", "too many", "at most")


def get_text_embedding(text: str, model: str = GEMINI_EMBEDDING_MODEL) -> List[float]:
    if not text or not text.strip():
        raise ValueError("Text cannot be empty for embedding generation.")

    keys = get_api_keys()
    last_error = ""

    for idx, key in enumerate(keys):
        try:
            client = genai.Client(api_key=key)
            response = client.models.embed_content(
                model=model,
                contents=text,
            )
            if not response.embeddings:
                raise ValueError("No embeddings returned by the API.")
            return list(response.embeddings[0].values)
        except APIError as e:
            last_error = e.message
            if any(term in str(e).lower() for term in ["429", "503", "quota", "resource_exhausted"]) and idx < len(keys) - 1:
                continue
            raise RuntimeError(f"Gemini Embedding API Error: {e.message}")
        except Exception as e:
            raise RuntimeError(f"Unexpected error during embedding generation: {str(e)}")

    raise RuntimeError(f"All API keys rate-limited during embedding. Last error: {last_error}")


def _is_rate_limited(error: APIError) -> bool:
    return error.code in (429, 503) or any(term in str(error).lower() for term in _RATE_LIMIT_TERMS)


def _is_payload_too_large(error: APIError) -> bool:
    """HTTP 413, or a 400 whose message names a size or count limit. Any other 400 is a plain error: nothing is guessed."""
    if error.code == 413:
        return True
    message = (error.message or "").lower()
    return error.code == 400 and any(hint in message for hint in _SIZE_HINTS)


def _retry_after_seconds(message: str) -> Optional[float]:
    """The wait the service asked for ("retry in 34.5s"), or `None` when it asked for none."""
    found = re.search(r"retry in ([\d.]+)s", message, re.IGNORECASE)
    try:
        return float(found.group(1)) if found else None
    except ValueError:
        return None


def _embed_one_batch(keys: List[str], model: str, sub_batch: List[str]) -> List[List[float]]:
    """One request, rotating over the keys while they are rate limited. Raises `EmbeddingRateLimited` when every key
    is, `EmbeddingPayloadTooLarge` when the request is refused for its size, and `RuntimeError` for anything else,
    also for an answer that does not hold exactly one vector per text. Never sleeps: the caller owns the retry policy."""
    last_error = ""
    for idx, key in enumerate(keys):
        try:
            client = genai.Client(api_key=key)
            response = client.models.embed_content(
                model=model,
                contents=sub_batch,
            )
            if not response.embeddings:
                raise ValueError("No embeddings returned by the API.")
            vectors = [list(emb.values) for emb in response.embeddings]
        except APIError as e:
            last_error = e.message or str(e)
            if _is_payload_too_large(e):
                raise EmbeddingPayloadTooLarge(f"Gemini Batch Embedding API Error: {last_error}")
            if _is_rate_limited(e):
                if idx < len(keys) - 1:
                    continue
                raise EmbeddingRateLimited(
                    f"All API keys rate-limited during batch embedding. Last error: {last_error}",
                    _retry_after_seconds(last_error))
            raise RuntimeError(f"Gemini Batch Embedding API Error: {last_error}")
        except Exception as e:
            raise RuntimeError(f"Unexpected error during batch embedding generation: {str(e)}")
        if len(vectors) != len(sub_batch):
            raise RuntimeError(f"The embedding API returned {len(vectors)} vectors for {len(sub_batch)} texts.")
        return vectors
    raise EmbeddingRateLimited(f"All API keys rate-limited during batch embedding. Last error: {last_error}",
                               _retry_after_seconds(last_error))


def get_batch_embeddings(texts: List[str], model: str = GEMINI_EMBEDDING_MODEL) -> List[List[float]]:
    """One vector per text, in order. The texts travel in sub-batches bounded by `EMBED_BATCH_MAX_ITEMS` and
    `EMBED_BATCH_MAX_CHARS` (a text longer than the character limit is sent alone, never cut)."""
    if not texts:
        return []

    keys = get_api_keys()
    limits = get_embed_batch_settings()
    all_embeddings: List[List[float]] = []
    for start, stop in plan_batches(texts, limits.max_items, limits.max_chars):
        all_embeddings.extend(_embed_one_batch(keys, model, texts[start:stop]))
    return all_embeddings
