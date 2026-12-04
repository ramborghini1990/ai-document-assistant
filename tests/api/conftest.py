"""Fixtures for the API tests: the real FastAPI app on an injected `ServiceContext` (real SQLite repositories on the
`isolated_database` fixture, fakes for the model, vector and loader ports). Nothing here touches the network."""
from datetime import datetime
from types import SimpleNamespace
from typing import Dict, Optional

import pytest
from fastapi.testclient import TestClient

from api.main import create_app
from app.services.context import ServiceContext
from app.storage.factory import build_sqlite_repositories
from api_support import MODULE, REVIEWER, SCHEMA, TODAY, UploadLoader  # noqa: F401
from auth_support import AUDIENCE, ISSUER, write_public_key
from app.services.staging import FilesystemStaging
from fakes_support import FakeAnswers, FakeEmbedder, FakeExtractor, FakeIndex, ManualJobQueue


@pytest.fixture(autouse=True)
def header_mode(clean_auth_env, monkeypatch) -> None:
    """Header mode is an explicit opt-in (ADR 0009) and the endpoint tests use it; `jwt_mode` replaces it."""
    monkeypatch.setenv("AUTH_MODE", "headers")


@pytest.fixture
def jwt_mode(header_mode, monkeypatch, tmp_path) -> None:
    """Verified bearer tokens, against a public key generated for the test run (`auth_support`)."""
    for name, value in {"AUTH_MODE": "jwt", "AUTH_ISSUER": ISSUER, "AUTH_AUDIENCE": AUDIENCE,
                        "AUTH_PUBLIC_KEY_FILE": str(write_public_key(tmp_path))}.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def fakes() -> SimpleNamespace:
    return SimpleNamespace(loader=UploadLoader(), embedder=FakeEmbedder(), index=FakeIndex(), answers=FakeAnswers(),
                           extractor=FakeExtractor())


@pytest.fixture
def job_queue() -> ManualJobQueue:
    """The queue behind the job endpoints: it records what was enqueued; a test runs it with `job_queue.run_next()`."""
    return ManualJobQueue()


@pytest.fixture
def base_ctx(fakes: SimpleNamespace, job_queue: ManualJobQueue, tmp_path) -> ServiceContext:
    context = ServiceContext(repos=build_sqlite_repositories(), loader=fakes.loader, embedder=fakes.embedder,
                             index=fakes.index, answers=fakes.answers, extract_fn=fakes.extractor,
                             today=lambda: TODAY, now=lambda: datetime(2026, 12, 2, 10, 30, 0),
                             jobs=job_queue, staging=FilesystemStaging(tmp_path / "staging"))
    job_queue.bind(context)
    return context


@pytest.fixture
def client(base_ctx: ServiceContext) -> TestClient:
    """`raise_server_exceptions=False`: a 500 is a response here, as it is for a real client."""
    return TestClient(create_app(lambda: base_ctx), raise_server_exceptions=False)


@pytest.fixture
def upload(client: TestClient):
    """`upload(name, text, headers=None)` posts one file and returns the response."""

    def _upload(name: str = "fattura.pdf", text: str = "contenuto del documento",
                headers: Optional[Dict[str, str]] = None):
        return client.post("/v1/documents", files={"file": (name, text.encode("utf-8"), "application/octet-stream")},
                           headers=headers if headers is not None else REVIEWER)

    return _upload


@pytest.fixture
def doc(upload):
    """`doc(name, text, headers=None)` uploads and returns the new document id (asserting success)."""

    def _doc(name: str = "fattura.pdf", text: str = "contenuto del documento",
             headers: Optional[Dict[str, str]] = None) -> str:
        res = upload(name, text, headers)
        assert res.status_code == 201, res.text
        return str(res.json()["document_id"])

    return _doc


@pytest.fixture
def extracted(client: TestClient, doc):
    """Two documents (a.pdf, b.pdf) extracted for the training schema. Returns (ids, extract response)."""
    ids = [doc("a.pdf", "alfa"), doc("b.pdf", "beta")]
    res = client.post("/v1/extraction/manual", json={"document_ids": ids, "module_id": MODULE, "schema_name": SCHEMA},
                      headers=REVIEWER)
    assert res.status_code == 200, res.text
    return ids, res
