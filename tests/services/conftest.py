"""Fixtures for the service tests: fakes for the model / vector ports, real SQLite repositories on the
`isolated_database` fixture (autouse in tests/conftest.py)."""
from datetime import datetime
from types import SimpleNamespace
from typing import Optional

import pytest

from app.database.database import create_user
from app.services.context import ServiceContext
from app.services.ingestion import ingest_document
from app.storage.factory import build_sqlite_repositories
from fakes_support import BytesLoader, FakeAnswers, FakeEmbedder, FakeExtractor, FakeIndex, FakeLoader, ManualJobQueue
from svc_support import TODAY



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


@pytest.fixture
def queue() -> ManualJobQueue:
    return ManualJobQueue()


@pytest.fixture
def staging(tmp_path):
    from app.services.staging import FilesystemStaging
    return FilesystemStaging(tmp_path / "staging")


@pytest.fixture
def jctx(ctx: ServiceContext, queue: ManualJobQueue, staging) -> ServiceContext:
    """The default-tenant context with jobs enabled: a manual queue, real staging on a temp dir, a loader that reads
    the staged bytes as text. `queue.run_next()` runs a job exactly as a worker would."""
    import dataclasses
    context = dataclasses.replace(ctx, jobs=queue, staging=staging, loader=BytesLoader())
    queue.bind(context)
    return context
