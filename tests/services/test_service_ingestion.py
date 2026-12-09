"""Ingestion and workspace lifecycle: characterization of `process_single_document` / `remove_single_document` /
`_reset_vector_index_callback` of the old Streamlit module, plus the failure paths that must leave nothing behind."""
from types import SimpleNamespace

import pytest

from app.services.errors import UnreadableDocument
from app.services.ingestion import ingest_document, list_workspace, remove_document, reset_workspace, workspace
from app.storage.errors import NotFound


def _file(name="fattura.pdf", text="contenuto del documento", **extra):
    return SimpleNamespace(name=name, pages=[{"page_number": 1, "text": text, "is_scanned": False}], **extra)


@pytest.mark.offline
def test_ingest_persists_document_pages_and_chunks_under_one_id(ctx, fakes):
    steps = []
    result = ingest_document(ctx, _file(), "fattura.pdf", on_step=lambda f, label: steps.append((f, label)))
    stored = ctx.repos.documents.get(result.document_id)
    assert stored is not None and stored.filename == "fattura.pdf" and stored.user_id == ctx.user_id
    assert ctx.repos.documents.get_pages(result.document_id)[0]["document_name"] == "fattura.pdf"
    assert result.chunks == 1 and result.pages == 1
    assert {c["document_id"] for c in fakes.index.chunks} == {result.document_id}
    assert [round(f, 2) for f, _ in steps] == [0.05, 0.2, 0.35, 0.85]


@pytest.mark.offline
def test_list_workspace_returns_document_refs_with_the_session_shape(ctx, upload):
    first, second = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    docs = list_workspace(ctx, [second.document_id, first.document_id])
    assert [d.name for d in docs] == ["b.pdf", "a.pdf"]                          # the order of the ids
    assert docs[0].to_dict().keys() == {"id", "chunks", "pages", "status"}
    assert docs[0].status == "Ready" and docs[0].chunks == 1 and docs[0].pages[0]["text"] == "beta"


@pytest.mark.offline
def test_same_filename_twice_gets_distinct_ids_and_keeps_both_chunk_sets(ctx, fakes, upload):
    a, b = upload(text="contenuto di A"), upload(text="contenuto di B")
    assert a.document_id != b.document_id
    assert fakes.index.texts() == ["contenuto di A", "contenuto di B"]


@pytest.mark.offline
def test_unreadable_document_raises_and_persists_nothing(ctx, fakes):
    with pytest.raises(UnreadableDocument, match="corrotto"):
        ingest_document(ctx, _file(error="file corrotto"), "x.pdf")
    with pytest.raises(UnreadableDocument, match="Nessun testo leggibile"):
        ingest_document(ctx, SimpleNamespace(name="x.pdf", pages=[]), "x.pdf")
    assert ctx.repos.documents.list_documents(include_removed=True) == [] and fakes.index.chunks == []


@pytest.mark.offline
def test_document_without_valid_chunks_raises_and_persists_nothing(ctx, fakes):
    with pytest.raises(UnreadableDocument, match="chunk"):
        ingest_document(ctx, _file(text=""), "vuoto.pdf")
    assert ctx.repos.documents.list_documents(include_removed=True) == [] and fakes.index.chunks == []


@pytest.mark.offline
def test_embedding_failure_leaves_no_row_and_no_chunks(ctx, fakes):
    fakes.embedder.fail = True
    with pytest.raises(RuntimeError, match="embedding service down"):
        ingest_document(ctx, _file(), "fattura.pdf")
    assert ctx.repos.documents.list_documents(include_removed=True) == [] and fakes.index.chunks == []


@pytest.mark.offline
def test_index_failure_marks_the_document_removed_and_leaves_no_chunks(ctx, fakes):
    fakes.index.fail_add = True
    with pytest.raises(RuntimeError, match="index unavailable"):
        ingest_document(ctx, _file(), "fattura.pdf")
    assert ctx.repos.documents.list_documents() == []                            # not visible
    (gone,) = ctx.repos.documents.list_documents(include_removed=True)
    assert gone.removed_at is not None and ctx.repos.documents.get_pages(gone.document_id, ) == ()
    assert fakes.index.chunks == [] and fakes.index.removed == [gone.document_id]


@pytest.mark.offline
def test_page_save_failure_rolls_back_the_document_row(ctx, fakes, monkeypatch):
    def boom(*args, **kwargs):
        raise ValueError("pages[0].text must be a str")

    monkeypatch.setattr(ctx.repos.documents, "save_pages", boom)
    with pytest.raises(ValueError, match="pages"):
        ingest_document(ctx, _file(), "fattura.pdf")
    assert ctx.repos.documents.list_documents() == [] and fakes.index.chunks == []


@pytest.mark.offline
@pytest.mark.parametrize("name", ["", "   "])
def test_blank_file_name_is_rejected(ctx, name):
    with pytest.raises(ValueError, match="name"):
        ingest_document(ctx, _file(), name)


@pytest.mark.offline
def test_remove_document_keeps_the_other_uploads_chunks_and_pages(ctx, fakes, upload):
    a, b = upload(text="contenuto di A"), upload(text="contenuto di B")
    remove_document(ctx, a.document_id)
    assert fakes.index.texts() == ["contenuto di B"]
    assert ctx.repos.documents.get(a.document_id) is None and ctx.repos.documents.get(b.document_id) is not None
    assert [d.name for d in list_workspace(ctx, [a.document_id, b.document_id])] == ["fattura.pdf"]


@pytest.mark.offline
def test_remove_unknown_or_foreign_tenant_document_raises_and_touches_nothing(ctx, other_tenant, fakes, upload):
    mine = upload()
    with pytest.raises(NotFound):
        remove_document(ctx, "no-such-id")
    with pytest.raises(NotFound):
        remove_document(other_tenant, mine.document_id)
    assert ctx.repos.documents.get(mine.document_id) is not None
    assert fakes.index.removed == [] and len(fakes.index.chunks) == 1


@pytest.mark.offline
def test_reset_workspace_removes_only_the_given_ids_and_empty_means_nothing(ctx, fakes, upload):
    a = upload(text="contenuto di A")
    upload(text="contenuto di B")
    assert reset_workspace(ctx, []) == 0                                         # an empty scope is "nothing"
    assert len(fakes.index.chunks) == 2
    assert reset_workspace(ctx, [a.document_id, "already-gone"]) == 1            # unknown ids are skipped
    assert fakes.index.texts() == ["contenuto di B"]


@pytest.mark.offline
def test_list_workspace_skips_removed_and_foreign_documents(ctx, other_tenant, upload):
    mine, gone = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    remove_document(ctx, gone.document_id)
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    assert [d.name for d in list_workspace(ctx, [mine.document_id, gone.document_id, theirs.document_id])] == ["a.pdf"]


@pytest.mark.offline
def test_workspace_is_the_session_or_the_tenant_archive_never_another_tenants(ctx, other_tenant, upload):
    mine, other = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    upload("t.pdf", "terzo", context=other_tenant)
    assert [d.name for d in workspace(ctx, [mine.document_id], whole_archive=False)] == ["a.pdf"]
    assert workspace(ctx, [], whole_archive=False) == []
    assert {d.document_id for d in workspace(ctx, [], whole_archive=True)} == {mine.document_id, other.document_id}


# ----------------------------------------------------------------------------- tenancy of the vector index (ADR 0008)
@pytest.mark.offline
def test_ingestion_counting_and_removal_pass_the_context_tenant_to_the_index(other_tenant, fakes, upload):
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    list_workspace(other_tenant, [theirs.document_id])
    remove_document(other_tenant, theirs.document_id)
    assert fakes.index.tenants == [("add", "tenant-b"), ("count", "tenant-b"), ("remove", "tenant-b")]


@pytest.mark.offline
def test_the_ingestion_rollback_passes_the_context_tenant_to_the_index(other_tenant, fakes):
    fakes.index.fail_add = True
    with pytest.raises(RuntimeError, match="index unavailable"):
        ingest_document(other_tenant, _file(), "fattura.pdf")
    assert fakes.index.tenants == [("add", "tenant-b"), ("remove", "tenant-b")]


# ----------------------------------------------------------------------------- large documents (ADR 0015)
def _long_file(chunks: int):
    """One page of about `chunks` chunks (the default chunk step is 800 characters)."""
    return _file(text="".join(f"riga {i:05d} " + "x" * 30 + "\n" for i in range(chunks * 800 // 42 + 1)))


@pytest.fixture
def quiet(ctx):
    """The context with a sleep that never sleeps, and its record of the waits."""
    import dataclasses
    waits = []
    return dataclasses.replace(ctx, sleep=waits.append), waits


@pytest.mark.offline
def test_a_large_document_is_embedded_in_several_calls_and_stored_whole_and_in_order(quiet, fakes, monkeypatch):
    context, _ = quiet
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "40")
    result = ingest_document(context, _long_file(130), "grande.pdf")
    assert result.chunks > 120 and len(fakes.embedder.sizes) >= 4 and max(fakes.embedder.sizes) <= 40
    assert sum(fakes.embedder.sizes) == result.chunks
    assert [c["text"] for c in fakes.index.chunks] == fakes.embedder.seen
    assert {c["document_id"] for c in fakes.index.chunks} == {result.document_id}


@pytest.mark.offline
def test_progress_of_a_large_document_is_real_monotonic_and_stays_between_the_fixed_steps(quiet, fakes, monkeypatch):
    context, _ = quiet
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "30")
    steps = []
    ingest_document(context, _long_file(100), "grande.pdf", on_step=lambda f, label: steps.append((f, label)))
    fractions = [f for f, _ in steps]
    assert fractions == sorted(fractions) and fractions[0] == 0.05 and round(fractions[-1], 2) == 0.85
    embedding = [(f, label) for f, label in steps if "indicizzazione vettoriale" in label and "/" in label]
    assert len(embedding) >= 2 and all(0.35 < f < 0.85 for f, _ in embedding)
    assert embedding[0][1].endswith(f"30/{embedding[0][1].split('/')[-1]}")


@pytest.mark.offline
def test_a_rate_limit_is_waited_out_and_reported_with_the_wait(quiet, fakes):
    from app.rag.errors import EmbeddingRateLimited
    context, waits = quiet
    fakes.embedder.script = [EmbeddingRateLimited("busy")]
    steps = []
    result = ingest_document(context, _file(), "fattura.pdf", on_step=lambda f, label: steps.append((f, label)))
    assert result.chunks == 1 and waits == [2]
    assert any("attesa di 2 s" in label for _, label in steps)


@pytest.mark.offline
def test_a_failure_midway_leaves_no_row_no_pages_and_no_chunks(quiet, fakes, monkeypatch):
    context, _ = quiet
    monkeypatch.setenv("EMBED_BATCH_MAX_ITEMS", "20")
    fakes.embedder.script = [None, None, RuntimeError("embedding service down")]
    with pytest.raises(RuntimeError, match="embedding service down"):
        ingest_document(context, _long_file(100), "grande.pdf")
    assert context.repos.documents.list_documents(include_removed=True) == [] and fakes.index.chunks == []
    assert fakes.embedder.calls == 3                                     # not retried


@pytest.mark.offline
def test_an_exhausted_rate_limit_raises_the_typed_error_and_persists_nothing(quiet, fakes, monkeypatch):
    from app.rag.errors import EmbeddingRateLimited
    context, waits = quiet
    monkeypatch.setenv("EMBED_RATE_LIMIT_ATTEMPTS", "2")
    fakes.embedder.script = [EmbeddingRateLimited("busy")] * 4
    with pytest.raises(EmbeddingRateLimited):
        ingest_document(context, _file(), "fattura.pdf")
    assert waits == [2]
    assert context.repos.documents.list_documents(include_removed=True) == [] and fakes.index.chunks == []


@pytest.mark.offline
def test_a_single_chunk_refused_for_its_size_fails_the_upload_without_cutting_it(quiet, fakes):
    from app.rag.errors import EmbeddingPayloadTooLarge
    context, _ = quiet
    fakes.embedder.max_chars = 10
    with pytest.raises(EmbeddingPayloadTooLarge):
        ingest_document(context, _file(text="un testo piu' lungo di dieci caratteri"), "fattura.pdf")
    assert fakes.embedder.seen == [] and fakes.index.chunks == []
