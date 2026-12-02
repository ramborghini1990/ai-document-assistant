"""Fixtures for the service tests: fakes for the model / vector ports, real SQLite repositories on the
`isolated_database` fixture (autouse in tests/conftest.py)."""
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Sequence

import pytest

from app.database.database import create_user
from app.extraction.extractor import finalize_record, normalize_field
from app.extraction.registry import resolve_schema
from app.services.context import ServiceContext
from app.services.ingestion import ingest_document
from app.storage.factory import build_sqlite_repositories
from svc_support import TODAY, VECTOR


class FakeLoader:
    def load(self, file: Any, filename: str) -> List[Dict[str, Any]]:
        if getattr(file, "error", None):
            raise ValueError(file.error)
        return [dict(p) for p in file.pages]


class FakeEmbedder:
    def __init__(self) -> None:
        self.fail = False
        self.calls = 0

    def embed(self, texts: Sequence[str]) -> List[List[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedding service down")
        return [list(VECTOR) for _ in texts]


class FakeIndex:
    """In-memory vector index keyed by upload id."""

    def __init__(self) -> None:
        self.chunks: List[Dict[str, Any]] = []
        self.fail_add = False
        self.fail_retrieve = False
        self.removed: List[str] = []

    def add_chunks(self, chunks: Sequence[Dict[str, Any]], embeddings: Sequence[Sequence[float]]) -> int:
        if self.fail_add:
            raise RuntimeError("index unavailable")
        self.chunks.extend(dict(c) for c in chunks)
        return len(chunks)

    def remove_document(self, document_id: str) -> None:
        self.removed.append(document_id)
        self.chunks = [c for c in self.chunks if c.get("document_id") != document_id]

    def count_chunks(self, document_id: str) -> int:
        return sum(1 for c in self.chunks if c.get("document_id") == document_id)

    def retrieve(self, query: str, document_ids: Sequence[str], top_k: int) -> List[Dict[str, Any]]:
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


@pytest.fixture
def fakes() -> SimpleNamespace:
    return SimpleNamespace(loader=FakeLoader(), embedder=FakeEmbedder(), index=FakeIndex(), answers=FakeAnswers(),
                           extractor=FakeExtractor())


@pytest.fixture
def ctx(fakes: SimpleNamespace) -> ServiceContext:
    base = ServiceContext(repos=build_sqlite_repositories(), loader=fakes.loader, embedder=fakes.embedder,
                          index=fakes.index, answers=fakes.answers, extract_fn=fakes.extractor,
                          today=lambda: TODAY, now=lambda: datetime(2026, 12, 2, 10, 30, 0))
    return base.for_user(create_user())


@pytest.fixture
def other_tenant(ctx: ServiceContext) -> ServiceContext:
    """Same stores and a second tenant: it must never see or touch the default tenant's rows."""
    import dataclasses
    return dataclasses.replace(ctx, tenant_id="tenant-b")


@pytest.fixture
def upload(ctx: ServiceContext):
    """`upload(name, text)` ingests a one-page document and returns its IngestResult."""

    def _upload(name: str = "fattura.pdf", text: str = "contenuto del documento", context: Optional[ServiceContext] = None):
        file = SimpleNamespace(name=name, pages=[{"page_number": 1, "text": text, "is_scanned": False}])
        return ingest_document(context or ctx, file, name)

    return _upload
