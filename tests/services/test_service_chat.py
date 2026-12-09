"""Chat service: retrieval and structured context are scoped to the workspace's documents; a failed exchange saves
nothing."""
import pytest

from app.ai.prompts import build_chat_structured_context, build_rag_prompt
from app.config import RAG_TOP_K
from app.services import chat
from app.services.errors import AnswerFailed, NoDocuments
from app.services.extraction import load_payload, run_manual_extraction
from app.storage.errors import NotFound
from svc_support import MODULE, SCHEMA


@pytest.fixture
def conversation(ctx):
    return chat.new_conversation(ctx)


@pytest.mark.offline
def test_start_session_creates_a_user_and_an_empty_conversation(ctx):
    user_id, conversation_id = chat.start_session(ctx)
    assert user_id and conversation_id and chat.history(ctx, conversation_id) == []


@pytest.mark.offline
def test_answer_saves_both_messages_after_success(ctx, fakes, conversation, upload):
    a = upload("a.pdf", "alfa")
    answer = chat.answer_question(ctx, conversation, "Quando scade il corso?", [a.document_id])
    assert answer == "risposta di prova"
    assert [(m["role"], m["content"]) for m in chat.history(ctx, conversation)] == [
        ("user", "Quando scade il corso?"), ("assistant", "risposta di prova")]


@pytest.mark.offline
@pytest.mark.parametrize("failure", ["answers", "index"])
def test_a_failure_saves_neither_message_and_raises_answer_failed(ctx, fakes, conversation, upload, failure):
    a = upload("a.pdf", "alfa")
    if failure == "answers":
        fakes.answers.fail = True
    else:
        fakes.index.fail_retrieve = True
    with pytest.raises(AnswerFailed):
        chat.answer_question(ctx, conversation, "domanda", [a.document_id])
    assert chat.history(ctx, conversation) == []


@pytest.mark.offline
@pytest.mark.parametrize("query", ["", "   "])
def test_a_blank_question_is_rejected_before_any_call(ctx, fakes, conversation, upload, query):
    a = upload("a.pdf", "alfa")
    with pytest.raises(ValueError, match="domanda"):
        chat.answer_question(ctx, conversation, query, [a.document_id])
    assert fakes.answers.prompts == [] and chat.history(ctx, conversation) == []


@pytest.mark.offline
def test_an_empty_or_foreign_workspace_raises_no_documents_before_any_model_call(ctx, other_tenant, fakes,
                                                                                conversation, upload):
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    for ids in ([], [theirs.document_id], ["removed-id"]):
        with pytest.raises(NoDocuments):
            chat.answer_question(ctx, conversation, "domanda", ids)
    assert fakes.answers.prompts == [] and chat.history(ctx, conversation) == []


@pytest.mark.offline
def test_retrieval_is_scoped_to_the_workspace_ids(ctx, fakes, conversation, upload):
    upload("fattura.pdf", "contenuto di A")
    b = upload("fattura.pdf", "contenuto di B")
    chat.answer_question(ctx, conversation, "importo", [b.document_id])
    prompt = fakes.answers.prompts[-1]
    assert "contenuto di B" in prompt and "contenuto di A" not in prompt


@pytest.mark.offline
def test_structured_context_comes_only_from_the_workspace_documents(ctx, fakes, conversation, upload):
    a, b = upload("a.pdf", "alfa"), upload("b.pdf", "beta")
    fakes.extractor.due.update({"a.pdf": "2027-01-31", "b.pdf": "2027-06-30"})
    run_manual_extraction(ctx, [a.document_id, b.document_id], MODULE, SCHEMA)
    chat.answer_question(ctx, conversation, "scadenze", [a.document_id])
    prompt = fakes.answers.prompts[-1]
    assert "2027-01-31" in prompt and "2027-06-30" not in prompt


@pytest.mark.offline
def test_the_prompt_is_the_unchanged_build_rag_prompt(ctx, fakes, conversation, upload):
    a = upload("a.pdf", "alfa")
    run_manual_extraction(ctx, [a.document_id], MODULE, SCHEMA)
    chat.answer_question(ctx, conversation, "scadenze", [a.document_id])
    chat_ctx = build_chat_structured_context(load_payload(ctx, [a.document_id]), ["a.pdf"])
    chunks = fakes.index.retrieve("scadenze", [a.document_id], RAG_TOP_K)
    assert fakes.answers.prompts[-1] == build_rag_prompt("scadenze", chunks, structured_context=chat_ctx.text,
                                                         domain_guidelines=chat_ctx.guidelines)


# ----------------------------------------------------------------------------- stored history (characterization)
@pytest.mark.offline
def test_history_is_returned_oldest_first_in_insertion_order(ctx, conversation, upload):
    a = upload("a.pdf", "alfa")
    for question in ("terza", "prima", "seconda"):                    # the order of asking, not of the text
        chat.answer_question(ctx, conversation, question, [a.document_id])
    found = chat.history(ctx, conversation)
    assert [m["content"] for m in found if m["role"] == "user"] == ["terza", "prima", "seconda"]
    assert [m["role"] for m in found] == ["user", "assistant"] * 3
    assert all(set(m) == {"id", "role", "content", "created_at"} for m in found)


@pytest.mark.offline
def test_history_of_an_unknown_conversation_is_empty(ctx):
    assert chat.history(ctx, "mai-esistita") == []


# ----------------------------------------------------------------------------- tenancy and atomicity (ADR 0007)
@pytest.mark.offline
def test_a_foreign_conversation_is_not_found_before_any_model_call(ctx, other_tenant, fakes, conversation, upload):
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    for target in (conversation, "mai-esistita"):
        with pytest.raises(NotFound):
            chat.answer_question(other_tenant, target, "domanda", [theirs.document_id])
    assert fakes.answers.prompts == [] and chat.history(ctx, conversation) == []
    assert chat.history(other_tenant, conversation) == []
    with pytest.raises(NotFound):                                          # the same user id, another tenant
        chat.require_conversation(other_tenant, conversation)


@pytest.mark.offline
def test_a_failed_save_leaves_neither_message(ctx, fakes, conversation, upload, monkeypatch):
    a = upload("a.pdf", "alfa")
    monkeypatch.setattr(fakes.answers, "answer", lambda prompt: None)     # the second message cannot be stored
    with pytest.raises(ValueError):
        chat.answer_question(ctx, conversation, "domanda", [a.document_id])
    assert chat.history(ctx, conversation) == []


@pytest.mark.offline
def test_retrieval_passes_the_context_tenant_to_the_index(other_tenant, fakes, upload):
    theirs = upload("t.pdf", "terzo", context=other_tenant)
    conversation = chat.start_session(other_tenant)[1]
    fakes.index.tenants.clear()
    chat.answer_question(other_tenant, conversation, "importo", [theirs.document_id])
    assert fakes.index.tenants == [("count", "tenant-b"), ("retrieve", "tenant-b")]


# ----------------------------------------------------------------------------- large workspaces (ADR 0015)
from types import SimpleNamespace  # noqa: E402

from app.ai.prompts import ContextPageOutOfRange  # noqa: E402
from app.services.ingestion import ingest_document  # noqa: E402


def _long_text(characters):
    return "".join(f"riga {i:06d} " + "y" * 30 + "\n" for i in range(characters // 42 + 1))[:characters]


def _context_of(prompt):
    return prompt.split("DOCUMENT CONTEXT:\n", 1)[1].split("\n---\n\nUSER QUESTION:", 1)[0]


@pytest.fixture
def small_limits(monkeypatch):
    """A workspace of 20+ chunks counts as large, and 12 sources are retrieved there."""
    monkeypatch.setenv("RAG_LARGE_DOC_CHUNKS", "20")
    monkeypatch.setenv("RAG_LARGE_TOP_K", "12")


def _upload_long(ctx, name="manuale.pdf", characters=60_000):
    text = _long_text(characters)
    file = SimpleNamespace(name=name, pages=[{"page_number": 1, "text": text, "is_scanned": False}])
    return ingest_document(ctx, file, name), text


@pytest.mark.offline
def test_a_small_workspace_keeps_the_legacy_top_k_and_prompt(ctx, fakes, conversation, upload, small_limits):
    a = upload("a.pdf", "alfa")
    chat.answer_question(ctx, conversation, "scadenze", [a.document_id])
    assert fakes.index.top_ks == [RAG_TOP_K]
    assert fakes.answers.prompts[-1] == build_rag_prompt("scadenze", fakes.index.retrieve("scadenze", [a.document_id], RAG_TOP_K),
                                                         structured_context="", domain_guidelines=())


@pytest.mark.offline
def test_a_large_workspace_retrieves_more_and_reads_adjacent_chunks_as_one_source(ctx, fakes, conversation, small_limits):
    done, text = _upload_long(ctx)
    assert done.chunks > 20
    chat.answer_question(ctx, conversation, "scadenze", [done.document_id])
    prompt = fakes.answers.prompts[-1]
    assert fakes.index.top_ks[-1] == 12 and prompt.count("[Source ") == 1       # 12 consecutive chunks: one passage
    assert text[:5000] in prompt                                                # the overlaps were removed exactly


@pytest.mark.offline
def test_the_path_is_chosen_by_the_chunks_of_the_workspace_not_of_the_tenant(ctx, fakes, conversation, upload, small_limits):
    _upload_long(ctx)                                                            # large, but not in this question
    small = upload("a.pdf", "alfa")
    chat.answer_question(ctx, conversation, "scadenze", [small.document_id])
    assert fakes.index.top_ks[-1] == RAG_TOP_K


class SpreadIndex:
    """Retrieves chosen chunks of one upload, to model a question whose answers lie far apart in a long document."""

    def __init__(self, inner, picks):
        self.inner, self.picks, self.tenants = inner, picks, []

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def retrieve(self, query, document_ids, top_k, *, tenant_id=None):
        mine = sorted((c for c in self.inner.chunks if c["document_id"] in set(document_ids)),
                      key=lambda c: c["chunk_index"])
        return [dict(mine[i]) for i in self.picks[:top_k]]


@pytest.mark.offline
def test_a_300_page_document_stays_within_the_budget_and_cites_every_page_it_used(ctx, fakes, conversation, monkeypatch):
    import dataclasses
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", "6000")
    pages = [{"page_number": n, "text": f"[pagina {n}] " + _long_text(2900), "is_scanned": False} for n in range(1, 301)]
    done = ingest_document(ctx, SimpleNamespace(name="norma.pdf", pages=pages), "norma.pdf")
    assert done.pages == 300 and done.chunks > 300                              # large without any setting: the default path
    picks = [5, 6, 7, 120, 121, 400, 401, 402, 650, 651, 900, 901]
    spread = SpreadIndex(fakes.index, picks)
    context = dataclasses.replace(ctx, index=spread)
    chat.answer_question(context, conversation, "dove si parla della scadenza?", [done.document_id])
    prompt = fakes.answers.prompts[-1]
    body = _context_of(prompt)
    assert len(body) <= 6000 and "FONTI NON INCLUSE" in body
    chosen = sorted((c for c in fakes.index.chunks), key=lambda c: c["chunk_index"])
    cited = {chosen[i]["page_number"] for i in picks}
    shown, note = body.split("FONTI NON INCLUSE", 1)
    in_note = {int(n) for part in note.split("pag. ")[1:] for n in _expand(part.split("\n")[0])}
    in_sources = {int(n) for line in shown.splitlines() if line.startswith("[Source ") for n in _expand(_pages_of(line))}
    assert in_sources and in_note and in_sources.isdisjoint(in_note - in_sources) and cited == in_sources | in_note


def _pages_of(header):
    label = header.split("|")[1].strip()
    return label.split(":")[1].strip()


def _expand(text):
    pages = []
    for part in text.split(","):
        part = part.strip()
        if "-" in part:
            first, last = part.split("-")
            pages.extend(range(int(first), int(last) + 1))
        elif part.isdigit():
            pages.append(int(part))
    return pages


@pytest.mark.offline
def test_a_later_context_page_answers_from_the_sources_the_first_left_out(ctx, fakes, conversation, small_limits, monkeypatch):
    import dataclasses
    monkeypatch.setenv("RAG_CONTEXT_MAX_CHARS", "5000")
    pages = [{"page_number": n, "text": _long_text(2900), "is_scanned": False} for n in range(1, 41)]
    done = ingest_document(ctx, SimpleNamespace(name="norma.pdf", pages=pages), "norma.pdf")
    context = dataclasses.replace(ctx, index=SpreadIndex(fakes.index, [3, 20, 40, 60, 80, 100, 120, 140, 150, 155, 158, 159]))
    chat.answer_question(context, conversation, "d1", [done.document_id])
    chat.answer_question(context, conversation, "d2", [done.document_id], context_page=2)
    first, second = (_context_of(p).split("FONTI NON INCLUSE")[0] for p in fakes.answers.prompts[-2:])
    ours = lambda text: {l.split("|")[0] for l in text.splitlines() if l.startswith("[Source ")}      # noqa: E731
    assert ours(first) and ours(second) and ours(first).isdisjoint(ours(second))


@pytest.mark.offline
def test_a_context_page_that_does_not_exist_fails_before_any_model_call_and_saves_nothing(ctx, fakes, conversation, upload,
                                                                                       small_limits):
    small = upload("a.pdf", "alfa")
    done, _ = _upload_long(ctx)
    for ids, page in (([small.document_id], 2), ([done.document_id], 99), ([done.document_id], 0)):
        with pytest.raises(ContextPageOutOfRange):
            chat.answer_question(ctx, conversation, "domanda", ids, context_page=page)
    assert fakes.answers.prompts == [] and chat.history(ctx, conversation) == []


@pytest.mark.offline
def test_a_legacy_chunk_without_a_position_is_budgeted_and_never_merged(ctx, fakes, conversation, small_limits, monkeypatch):
    import dataclasses
    done, _ = _upload_long(ctx)
    legacy = [{"text": f"vecchio {i}", "page_number": i, "document_name": "manuale.pdf", "document_id": done.document_id}
              for i in range(1, 6)]

    class LegacyIndex(SpreadIndex):
        def retrieve(self, query, document_ids, top_k, *, tenant_id=None):
            return [dict(c) for c in legacy]

    chat.answer_question(dataclasses.replace(ctx, index=LegacyIndex(fakes.index, [])), conversation, "d", [done.document_id])
    prompt = fakes.answers.prompts[-1]
    assert prompt.count("[Source ") == 5 and all(f"vecchio {i}" in prompt for i in range(1, 6))


@pytest.mark.offline
def test_the_large_path_is_scoped_to_the_workspace_ids_and_the_tenant(ctx, fakes, small_limits):
    mine, _ = _upload_long(ctx)
    _upload_long(ctx, name="altro.pdf")
    conversation_id = chat.new_conversation(ctx)
    fakes.index.tenants.clear()
    chat.answer_question(ctx, conversation_id, "domanda", [mine.document_id])
    assert fakes.index.scopes[-1] == (mine.document_id,)
    assert fakes.index.tenants == [("count", None), ("retrieve", None)]


@pytest.mark.offline
def test_a_failure_on_the_large_path_still_saves_nothing(ctx, fakes, conversation, small_limits):
    done, _ = _upload_long(ctx)
    fakes.answers.fail = True
    with pytest.raises(AnswerFailed):
        chat.answer_question(ctx, conversation, "domanda", [done.document_id])
    assert chat.history(ctx, conversation) == []
