"""The service layer on each backend, end to end: upload, extraction (also as a job), review, deadlines, alerts and
removal. Model and vector ports are fakes; the alert recipients and log stay on SQLite in both modes (ADR 0004)."""
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.domain.jobs import JobStatus
from app.services import alerts, deadlines, extraction, identity, ingestion, jobs, review
from app.services.context import ServiceContext
from app.services.staging import FilesystemStaging
from fakes_support import FakeAnswers, FakeEmbedder, FakeExtractor, FakeIndex, FakeLoader, ManualJobQueue

MODULE, SCHEMA = "iso_14001", "personnel_training"
TODAY = date(2026, 12, 3)


@pytest.fixture
def ctx(backend, tmp_path):
    queue = ManualJobQueue()
    context = ServiceContext(
        repos=backend.repos, loader=FakeLoader(), embedder=FakeEmbedder(), index=FakeIndex(), answers=FakeAnswers(),
        extract_fn=FakeExtractor(), today=lambda: TODAY, now=lambda: datetime(2026, 12, 3, 10, 0), jobs=queue,
        staging=FilesystemStaging(tmp_path / "staging")).for_user("revisore@azienda")
    identity.ensure_user(context, context.user_id)
    queue.bind(context)
    return context


@pytest.mark.offline
def test_a_document_goes_from_upload_to_removal(ctx):
    upload = SimpleNamespace(name="attestato.pdf", pages=[{"page_number": 1, "text": "Mario Rossi", "is_scanned": False}])
    doc = ingestion.ingest_document(ctx, upload, "attestato.pdf").document_id

    job = jobs.submit_manual_extraction(ctx, [doc], MODULE, SCHEMA)
    jobs.run_job(ctx, job.job.job_id)
    assert jobs.get_job(ctx, job.job.job_id).job.status is JobStatus.SUCCEEDED
    assert extraction.load_records(ctx, [doc], MODULE, SCHEMA)

    rows = review.review_rows(ctx, [doc], MODULE, SCHEMA)
    version = review.grid_version(ctx, [doc], MODULE, SCHEMA)
    rows[0]["nominativo_dipendente"] = "Maria Bianchi"
    review.save_review_rows(ctx, [doc], MODULE, SCHEMA, rows, expected_version=version)
    events = review.list_audit_events(ctx, doc)
    assert [e.field_name for e in events] == ["nominativo_dipendente"]

    assert deadlines.sync_deadlines(ctx, [doc]) == 1
    alerts.add_recipient("email", "qualita@azienda.it")
    assert alerts.readiness(ctx).n_deadlines == 1

    ingestion.remove_document(ctx, doc)
    assert ctx.repos.deadlines.list_active() == [] and alerts.readiness(ctx).n_deadlines == 0
    assert review.list_audit_events(ctx, doc) == events                      # the audit trail outlives the document
