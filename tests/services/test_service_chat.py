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
    assert fakes.index.tenants == [("retrieve", "tenant-b")]
