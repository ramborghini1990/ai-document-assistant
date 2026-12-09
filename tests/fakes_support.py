"""Offline fakes for the model, vector and loader ports, shared by `tests/services` and `tests/api`.

A plain module (not a conftest) so both suites import it by the same name: `tests/` is on `sys.path` through
`tests/conftest.py`."""
import dataclasses
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.extraction.extractor import finalize_record, normalize_field
from app.extraction.registry import resolve_schema

VECTOR = [1.0, 0.0, 0.0]


class FakeLoader:
    def load(self, file: Any, filename: str) -> List[Dict[str, Any]]:
        if getattr(file, "error", None):
            raise ValueError(file.error)
        return [dict(p) for p in file.pages]


class FakeEmbedder:
    def __init__(self) -> None:
        self.fail = False
        self.calls = 0
        self.script: List[Optional[Exception]] = []     # one entry per call: an error to raise, or None to answer
        self.sizes: List[int] = []                      # number of texts of every call, in order
        self.max_texts: Optional[int] = None            # a request with more texts is refused for its size
        self.max_chars: Optional[int] = None            # ... or with more characters in total
        self.seen: List[str] = []                       # every text that was answered, in order
        self.dimension_of = lambda text: len(VECTOR)    # vector size per text (to simulate a model that changes it)

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        from app.rag.errors import EmbeddingPayloadTooLarge
        self.calls += 1
        self.sizes.append(len(texts))
        if self.fail:
            raise RuntimeError("embedding service down")
        step = self.script.pop(0) if self.script else None
        if step is not None:
            raise step
        if (self.max_texts is not None and len(texts) > self.max_texts) or (
                self.max_chars is not None and sum(len(t) for t in texts) > self.max_chars):
            raise EmbeddingPayloadTooLarge("request too large")
        self.seen.extend(texts)
        return [[1.0] + [0.0] * (self.dimension_of(t) - 1) for t in texts]       # VECTOR itself at the default size


class FakeIndex:
    """In-memory vector index keyed by upload id."""

    def __init__(self) -> None:
        self.chunks: List[Dict[str, Any]] = []
        self.fail_add = False
        self.fail_retrieve = False
        self.removed: List[str] = []
        self.tenants: List[Tuple[str, Optional[str]]] = []      # (method, tenant_id) of every call
        self.top_ks: List[int] = []                             # `top_k` of every retrieval
        self.scopes: List[Tuple[str, ...]] = []                 # the document ids of every retrieval

    def add_chunks(self, chunks: Sequence[Dict[str, Any]], embeddings: Sequence[Sequence[float]], *,
                   tenant_id: Optional[str] = None) -> int:
        self.tenants.append(("add", tenant_id))
        if self.fail_add:
            raise RuntimeError("index unavailable")
        self.chunks.extend(dict(c) for c in chunks)
        return len(chunks)

    def remove_document(self, document_id: str, *, tenant_id: Optional[str] = None) -> None:
        self.tenants.append(("remove", tenant_id))
        self.removed.append(document_id)
        self.chunks = [c for c in self.chunks if c.get("document_id") != document_id]

    def count_chunks(self, document_id: str, *, tenant_id: Optional[str] = None) -> int:
        self.tenants.append(("count", tenant_id))
        return sum(1 for c in self.chunks if c.get("document_id") == document_id)

    def retrieve(self, query: str, document_ids: Sequence[str], top_k: int, *,
                 tenant_id: Optional[str] = None) -> List[Dict[str, Any]]:
        self.tenants.append(("retrieve", tenant_id))
        self.top_ks.append(top_k)
        self.scopes.append(tuple(document_ids))
        if self.fail_retrieve:
            raise RuntimeError("retrieval failed")
        ids = set(document_ids)
        return [dict(c) for c in self.chunks if c.get("document_id") in ids][:top_k]

    def texts(self) -> List[str]:
        return sorted(c["text"] for c in self.chunks)


class FakeAnswers:
    def __init__(self) -> None:
        self.prompts: List[str] = []
        self.fail = False

    def answer(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.fail:
            raise RuntimeError("model unavailable")
        return "risposta di prova"


class FakeExtractor:
    """Stand-in for `extract_structured_data`: one record per document, due date configurable per document name."""

    def __init__(self) -> None:
        self.calls: List[str] = []
        self.fail_for: Dict[str, str] = {}
        self.due: Dict[str, str] = {}
        self.default_due = "2027-01-31"
        self.drop_id = False                      # simulate an extractor that forgets the upload id
        self.extra_key = False                    # simulate a record with an unknown key

    def __call__(self, pages: List[Dict[str, Any]], schema_name: str, *, module_id: Optional[str] = None,
                 source_document: str = "", source_document_id: Optional[str] = None) -> Dict[str, Any]:
        self.calls.append(source_document)
        if source_document in self.fail_for:
            raise RuntimeError(self.fail_for[source_document])
        due = self.due.get(source_document, self.default_due)
        schema = resolve_schema(schema_name, module_id)       # same record shape as the real extractor
        raw = {"nominativo_dipendente": "Mario Rossi", "corso_descrizione": "Primo Soccorso",
               "data_scadenza_rinnovo": due}
        fields = {n: normalize_field(f, raw.get(n)) for n, f in schema.fields.items()}
        warnings = finalize_record(schema, fields)
        record: Dict[str, Any] = {"source_document": source_document, "source_page": 1, "record_key": "p1-r1",
                                  "fields": fields, "warnings": warnings}
        if not self.drop_id:
            record["source_document_id"] = source_document_id
        if self.extra_key:
            record["surprise"] = 1
        return {"schema": schema_name, "module_id": module_id, "records": [record]}


class BytesLoader:
    """Reads a staged / uploaded file as UTF-8 text, one page. A body starting with `ERROR:` simulates an unreadable file."""

    def load(self, file: Any, filename: str) -> List[Dict[str, Any]]:
        file.seek(0)
        text = file.read().decode("utf-8")
        if text.startswith("ERROR:"):
            raise ValueError(text)
        return [{"page_number": 1, "text": text, "is_scanned": False}]


class ManualJobQueue:
    """A `JobQueue` that only records what was enqueued; the test decides when (and whether) the job runs.
    `fail_with` makes `enqueue` raise, like a broker that is down."""

    def __init__(self) -> None:
        self.enqueued: List[Tuple[str, str]] = []
        self.fail_with: Optional[Exception] = None
        self._ctx: Any = None

    def bind(self, ctx: Any) -> None:
        self._ctx = ctx

    def enqueue(self, job_id: str, tenant_id: str) -> None:
        if self.fail_with is not None:
            raise self.fail_with
        self.enqueued.append((job_id, tenant_id))

    def run_next(self) -> None:
        from app.services.jobs import run_job
        job_id, tenant_id = self.enqueued.pop(0)
        run_job(dataclasses.replace(self._ctx, tenant_id=tenant_id), job_id)

    def run_all(self) -> None:
        while self.enqueued:
            self.run_next()
