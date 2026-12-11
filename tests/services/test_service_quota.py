"""Per-tenant model quota (ADR 0021): what is counted, what is refused before any model call, and what is given back."""
import dataclasses
import json
import logging
import threading
from types import SimpleNamespace

import pytest

from app.domain.quota import QuotaKind, Reservation
from app.rag.errors import EmbeddingRateLimited
from app.services import chat, extraction, quota
from app.services.errors import AnswerFailed, ExtractionFailed, NoDocuments, QuotaExceeded, ServiceError
from app.services.ingestion import ingest_document
from svc_support import MODULE, ROUTE, SCHEMA

PERIOD = "2026-12"                                    # `ctx.today` of the service tests is 2026-12-02
ENV = ("MODEL_QUOTA_EXTRACTION_MONTHLY", "MODEL_QUOTA_EMBEDDING_MONTHLY", "MODEL_QUOTA_ANSWER_MONTHLY",
       "MODEL_QUOTA_TENANT_OVERRIDES")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ENV:
        monkeypatch.delenv(name, raising=False)


def limit(monkeypatch, **per_kind):
    for kind, value in per_kind.items():
        monkeypatch.setenv(f"MODEL_QUOTA_{kind.upper()}_MONTHLY", str(value))


def used(ctx, kind, period=PERIOD):
    return ctx.repos.usage.used(period, kind.value, tenant_id=ctx.tenant_id)


def pages(count):
    return SimpleNamespace(name="f.pdf", pages=[{"page_number": n + 1, "text": f"pagina {n + 1} " + "testo " * 20,
                                                 "is_scanned": False} for n in range(count)])


# ----------------------------------------------------------------------------- the primitives
@pytest.mark.offline
def test_quota_exceeded_is_a_service_error_that_names_kind_limit_and_use():
    error = QuotaExceeded(QuotaKind.ANSWER, "2026-12", limit=5, used=5)
    assert isinstance(error, ServiceError)
    assert (error.kind, error.period, error.limit, error.used) == (QuotaKind.ANSWER, "2026-12", 5, 5)
    assert "2026-12" in str(error) and "5" in str(error)


@pytest.mark.offline
def test_without_a_limit_a_reservation_is_counted_and_never_refused(ctx):
    got = quota.reserve(ctx, QuotaKind.ANSWER, 3)
    assert got == Reservation(ctx.tenant_id or got.tenant_id, PERIOD, QuotaKind.ANSWER, 3)
    assert used(ctx, QuotaKind.ANSWER) == 3


@pytest.mark.offline
def test_a_reservation_over_the_limit_is_refused_and_takes_nothing(ctx, monkeypatch):
    limit(monkeypatch, answer=2)
    quota.reserve(ctx, QuotaKind.ANSWER, 2)
    with pytest.raises(QuotaExceeded) as raised:
        quota.reserve(ctx, QuotaKind.ANSWER)
    assert (raised.value.limit, raised.value.used, raised.value.kind) == (2, 2, QuotaKind.ANSWER)
    assert used(ctx, QuotaKind.ANSWER) == 2


@pytest.mark.offline
def test_a_limit_of_zero_allows_nothing(ctx, monkeypatch):
    limit(monkeypatch, answer=0)
    with pytest.raises(QuotaExceeded):
        quota.reserve(ctx, QuotaKind.ANSWER)


@pytest.mark.offline
def test_require_available_checks_without_taking(ctx, monkeypatch):
    limit(monkeypatch, embedding=3)
    quota.require_available(ctx, QuotaKind.EMBEDDING, 3)
    assert used(ctx, QuotaKind.EMBEDDING) == 0
    quota.reserve(ctx, QuotaKind.EMBEDDING, 1)
    with pytest.raises(QuotaExceeded):
        quota.require_available(ctx, QuotaKind.EMBEDDING, 3)
    assert used(ctx, QuotaKind.EMBEDDING) == 1


@pytest.mark.offline
def test_metered_keeps_the_units_on_success_and_gives_them_back_on_any_failure(ctx):
    with quota.metered(ctx, QuotaKind.ANSWER):
        pass
    assert used(ctx, QuotaKind.ANSWER) == 1
    with pytest.raises(KeyError):
        with quota.metered(ctx, QuotaKind.ANSWER, 2):
            assert used(ctx, QuotaKind.ANSWER) == 3
            raise KeyError("boom")
    assert used(ctx, QuotaKind.ANSWER) == 1


@pytest.mark.offline
def test_a_partial_refund_gives_back_only_those_units(ctx):
    got = quota.reserve(ctx, QuotaKind.EXTRACTION, 4)
    quota.refund(ctx, got, 3)
    assert used(ctx, QuotaKind.EXTRACTION) == 1
    quota.refund(ctx, got, 0)
    assert used(ctx, QuotaKind.EXTRACTION) == 1


@pytest.mark.offline
def test_a_refund_goes_back_to_the_month_it_was_taken_from(ctx):
    import datetime
    december = dataclasses.replace(ctx, today=lambda: datetime.date(2026, 12, 31))
    january = dataclasses.replace(ctx, today=lambda: datetime.date(2027, 1, 1))
    got = quota.reserve(december, QuotaKind.ANSWER)
    quota.reserve(january, QuotaKind.ANSWER, 2)
    quota.refund(january, got)                                    # the refund is made after midnight
    assert used(ctx, QuotaKind.ANSWER, "2026-12") == 0 and used(ctx, QuotaKind.ANSWER, "2027-01") == 2


@pytest.mark.offline
def test_a_refund_that_cannot_be_written_never_hides_the_original_error(ctx, caplog):
    class Unwritable:
        def __init__(self, inner):
            self.inner = inner

        def reserve(self, *a, **k):
            return self.inner.reserve(*a, **k)

        def used(self, *a, **k):
            return self.inner.used(*a, **k)

        def release(self, *a, **k):
            raise RuntimeError("database is locked")

    broken = dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, usage=Unwritable(ctx.repos.usage)))
    with caplog.at_level(logging.WARNING):
        with pytest.raises(KeyError):
            with quota.metered(broken, QuotaKind.ANSWER):
                raise KeyError("the real failure")
    assert "quota_refund_failed" in caplog.text
    assert used(ctx, QuotaKind.ANSWER) == 1                      # over-counted, never under-counted


@pytest.mark.offline
def test_tenants_have_their_own_counter_and_their_own_override(ctx, other_tenant, monkeypatch):
    limit(monkeypatch, answer=1)
    monkeypatch.setenv("MODEL_QUOTA_TENANT_OVERRIDES", json.dumps({"tenant-b": {"answer": 3}}))
    quota.reserve(ctx, QuotaKind.ANSWER)
    with pytest.raises(QuotaExceeded):
        quota.reserve(ctx, QuotaKind.ANSWER)                       # the default tenant is out
    for _ in range(3):
        quota.reserve(other_tenant, QuotaKind.ANSWER)              # tenant-b has its own, larger, allowance
    with pytest.raises(QuotaExceeded):
        quota.reserve(other_tenant, QuotaKind.ANSWER)
    assert used(ctx, QuotaKind.ANSWER) == 1 and used(other_tenant, QuotaKind.ANSWER) == 3


@pytest.mark.offline
def test_a_bad_quota_configuration_stops_the_call_instead_of_lifting_the_limit(ctx, monkeypatch):
    monkeypatch.setenv("MODEL_QUOTA_ANSWER_MONTHLY", "lots")
    with pytest.raises(ValueError, match="MODEL_QUOTA_ANSWER_MONTHLY"):
        quota.reserve(ctx, QuotaKind.ANSWER)
    assert used(ctx, QuotaKind.ANSWER) == 0


# ----------------------------------------------------------------------------- embedding (ingestion)
@pytest.mark.offline
def test_each_embedding_request_is_one_unit(ctx, fakes, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "2")
    result = ingest_document(ctx, pages(5), "f.pdf")
    assert result.chunks >= 3 and used(ctx, QuotaKind.EMBEDDING) == fakes.embedder.calls == -(-result.chunks // 2)


@pytest.mark.offline
def test_ingestion_over_the_limit_is_refused_before_the_first_model_call(ctx, fakes, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "1")
    limit(monkeypatch, embedding=2)
    with pytest.raises(QuotaExceeded):
        ingest_document(ctx, pages(4), "f.pdf")
    assert fakes.embedder.calls == 0 and used(ctx, QuotaKind.EMBEDDING) == 0
    assert fakes.index.chunks == []


@pytest.mark.offline
def test_a_failed_embedding_request_is_given_back(ctx, fakes):
    fakes.embedder.fail = True
    with pytest.raises(RuntimeError, match="embedding service down"):
        ingest_document(ctx, pages(1), "f.pdf")
    assert fakes.embedder.calls == 1 and used(ctx, QuotaKind.EMBEDDING) == 0


@pytest.mark.offline
def test_a_rate_limited_attempt_that_is_retried_counts_once(ctx, fakes):
    fakes.embedder.script = [EmbeddingRateLimited("busy", 0.0), EmbeddingRateLimited("busy", 0.0)]
    ingest_document(ctx, pages(1), "f.pdf")
    assert fakes.embedder.calls == 3 and used(ctx, QuotaKind.EMBEDDING) == 1


@pytest.mark.offline
def test_a_batch_split_for_its_size_counts_the_requests_that_were_answered(ctx, fakes):
    fakes.embedder.max_texts = 1
    result = ingest_document(ctx, pages(3), "f.pdf")
    assert fakes.embedder.calls > result.chunks                     # the refused attempts
    assert used(ctx, QuotaKind.EMBEDDING) == result.chunks         # one answered request per chunk


@pytest.mark.offline
def test_the_limit_reached_midway_by_another_process_stops_the_ingestion_and_keeps_what_was_delivered(
        ctx, fakes, monkeypatch):
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "1")
    limit(monkeypatch, embedding=3)
    real = fakes.embedder.embed

    def embed_then_lose_the_rest(texts):
        got = real(texts)
        ctx.repos.usage.reserve(PERIOD, "embedding", 2, limit=None, tenant_id=ctx.tenant_id)   # a worker elsewhere
        return got

    fakes.embedder.embed = embed_then_lose_the_rest
    with pytest.raises(QuotaExceeded):
        ingest_document(ctx, pages(3), "f.pdf")
    assert fakes.embedder.calls == 1 and used(ctx, QuotaKind.EMBEDDING) == 3        # 1 delivered + 2 taken elsewhere
    assert fakes.index.chunks == []                                                 # nothing half-indexed


# ----------------------------------------------------------------------------- chat answers
@pytest.fixture
def conversation(ctx):
    return chat.new_conversation(ctx)


@pytest.mark.offline
def test_each_answer_is_one_unit_and_the_one_over_the_limit_makes_no_model_call(ctx, fakes, conversation, upload,
                                                                                 monkeypatch):
    limit(monkeypatch, answer=1)
    doc = upload()
    chat.answer_question(ctx, conversation, "domanda uno", [doc.document_id])
    scopes_before = len(fakes.index.scopes)
    with pytest.raises(QuotaExceeded):                              # not wrapped into AnswerFailed
        chat.answer_question(ctx, conversation, "domanda due", [doc.document_id])
    assert len(fakes.answers.prompts) == 1 and len(fakes.index.scopes) == scopes_before   # no retrieval, no answer
    assert used(ctx, QuotaKind.ANSWER) == 1
    assert [m["role"] for m in chat.history(ctx, conversation)] == ["user", "assistant"]    # the refused one saved nothing


@pytest.mark.offline
@pytest.mark.parametrize("failure", ["answers", "retrieve"])
def test_a_failed_answer_is_given_back(ctx, fakes, conversation, upload, failure):
    doc = upload()
    if failure == "answers":
        fakes.answers.fail = True
    else:
        fakes.index.fail_retrieve = True
    with pytest.raises(AnswerFailed):
        chat.answer_question(ctx, conversation, "domanda", [doc.document_id])
    assert used(ctx, QuotaKind.ANSWER) == 0


@pytest.mark.offline
def test_a_page_that_does_not_exist_is_given_back(ctx, conversation, upload):
    doc = upload()
    with pytest.raises(ValueError):
        chat.answer_question(ctx, conversation, "domanda", [doc.document_id], context_page=2)
    assert used(ctx, QuotaKind.ANSWER) == 0


@pytest.mark.offline
def test_a_request_refused_for_its_shape_takes_no_unit(ctx, other_tenant, conversation, upload):
    doc = upload()
    with pytest.raises(ValueError):
        chat.answer_question(ctx, conversation, "  ", [doc.document_id])
    foreign_conversation = chat.start_session(other_tenant)[1]
    with pytest.raises(NoDocuments):                              # the document is the default tenant's, not tenant-b's
        chat.answer_question(other_tenant, foreign_conversation, "domanda", [doc.document_id])
    assert used(ctx, QuotaKind.ANSWER) == 0 and used(other_tenant, QuotaKind.ANSWER) == 0


@pytest.mark.offline
def test_a_saved_answer_stays_counted_even_when_nothing_else_fails(ctx, conversation, upload):
    doc = upload()
    chat.answer_question(ctx, conversation, "domanda", [doc.document_id])
    assert used(ctx, QuotaKind.ANSWER) == 1


# ----------------------------------------------------------------------------- extraction
def _two(upload):
    return [upload("a.pdf", "alfa").document_id, upload("b.pdf", "beta").document_id]


@pytest.mark.offline
def test_each_extracted_document_is_one_unit(ctx, upload):
    extraction.run_manual_extraction(ctx, _two(upload), MODULE, SCHEMA)
    assert used(ctx, QuotaKind.EXTRACTION) == 2


@pytest.mark.offline
def test_a_batch_that_does_not_fit_runs_nothing_and_saves_nothing(ctx, fakes, upload, monkeypatch):
    ids = _two(upload)
    limit(monkeypatch, extraction=1)
    with pytest.raises(QuotaExceeded):
        extraction.run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    assert fakes.extractor.calls == [] and used(ctx, QuotaKind.EXTRACTION) == 0
    assert extraction.load_payload(ctx, ids) == {}
    one = extraction.run_manual_extraction(ctx, ids[:1], MODULE, SCHEMA)       # what fits still runs
    assert one.total_records == 1 and used(ctx, QuotaKind.EXTRACTION) == 1


@pytest.mark.offline
def test_a_failed_document_is_given_back_and_the_delivered_one_is_kept(ctx, fakes, upload):
    fakes.extractor.fail_for["b.pdf"] = "model unavailable"
    outcome = extraction.run_manual_extraction(ctx, _two(upload), MODULE, SCHEMA)
    assert list(outcome.errors) == ["b.pdf"] and used(ctx, QuotaKind.EXTRACTION) == 1


@pytest.mark.offline
def test_a_request_refused_before_the_model_takes_no_unit(ctx, upload):
    ids = _two(upload)
    with pytest.raises(ExtractionFailed):
        extraction.run_manual_extraction(ctx, ids, "no_module", "no_schema")
    with pytest.raises(NoDocuments):
        extraction.run_manual_extraction(ctx, ["unknown"], MODULE, SCHEMA)
    assert used(ctx, QuotaKind.EXTRACTION) == 0


@pytest.mark.offline
def test_a_batch_that_raises_as_a_whole_is_given_back(ctx, upload, monkeypatch):
    ids = _two(upload)

    def broken(*args, **kwargs):
        raise RuntimeError("pool failed")

    monkeypatch.setattr(extraction, "run_batch_extraction", broken)
    with pytest.raises(RuntimeError, match="pool failed"):
        extraction.run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    assert used(ctx, QuotaKind.EXTRACTION) == 0


@pytest.mark.offline
def test_a_storage_failure_after_the_model_ran_keeps_the_units(ctx, upload, monkeypatch):
    """The model did the work and was paid: only a failed *operation* is given back."""
    ids = _two(upload)

    def unwritable(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(extraction, "_persist_batch", unwritable)
    with pytest.raises(RuntimeError, match="disk full"):
        extraction.run_manual_extraction(ctx, ids, MODULE, SCHEMA)
    assert used(ctx, QuotaKind.EXTRACTION) == 2


@pytest.mark.offline
def test_the_pipeline_counts_only_the_documents_it_extracts(ctx, upload):
    ids = _two(upload)
    routes = {i: ROUTE for i in ids}
    extraction.run_pipeline_extraction(ctx, ids, routes, {})
    assert used(ctx, QuotaKind.EXTRACTION) == 2
    extraction.run_pipeline_extraction(ctx, ids, routes, dict(routes))         # nothing pending: nothing counted
    assert used(ctx, QuotaKind.EXTRACTION) == 2


@pytest.mark.offline
def test_the_pipeline_over_the_limit_runs_nothing(ctx, fakes, upload, monkeypatch):
    ids = _two(upload)
    limit(monkeypatch, extraction=1)
    with pytest.raises(QuotaExceeded):
        extraction.run_pipeline_extraction(ctx, ids, {i: ROUTE for i in ids}, {})
    assert fakes.extractor.calls == [] and used(ctx, QuotaKind.EXTRACTION) == 0


@pytest.mark.offline
def test_every_quota_write_happens_on_the_calling_thread_never_on_a_worker(ctx, upload):
    """Worker threads call only `extract_fn` (app/services/CLAUDE.md): the reservation and the refund are made here."""
    ids = _two(upload) + [upload("c.pdf", "gamma").document_id]
    threads = set()

    class Spy:
        def __init__(self, inner):
            self.inner = inner

        def reserve(self, *a, **k):
            threads.add(threading.get_ident())
            return self.inner.reserve(*a, **k)

        def release(self, *a, **k):
            threads.add(threading.get_ident())
            return self.inner.release(*a, **k)

        def used(self, *a, **k):
            threads.add(threading.get_ident())
            return self.inner.used(*a, **k)

    spied = dataclasses.replace(ctx, repos=dataclasses.replace(ctx.repos, usage=Spy(ctx.repos.usage)))
    extraction.run_pipeline_extraction(spied, ids, {i: ROUTE for i in ids}, {})
    assert threads == {threading.get_ident()}


@pytest.mark.offline
def test_one_tenants_exhaustion_never_blocks_another(ctx, other_tenant, upload, monkeypatch):
    limit(monkeypatch, extraction=0)
    monkeypatch.setenv("MODEL_QUOTA_TENANT_OVERRIDES", json.dumps({"tenant-b": {"extraction": None}}))
    doc = upload("a.pdf", "alfa")
    with pytest.raises(QuotaExceeded):
        extraction.run_manual_extraction(ctx, [doc.document_id], MODULE, SCHEMA)
    foreign = upload("b.pdf", "beta", context=other_tenant)
    assert extraction.run_manual_extraction(other_tenant, [foreign.document_id], MODULE, SCHEMA).total_records == 1
