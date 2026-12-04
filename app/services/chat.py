"""Document chat (replaces the chat block of the Streamlit module): retrieval and the structured context are both
scoped to the workspace's documents."""
from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from app.ai.prompts import build_chat_structured_context, build_rag_prompt
from app.config import RAG_TOP_K
from app.services.context import ServiceContext
from app.services.errors import AnswerFailed, NoDocuments
from app.services.extraction import load_payload
from app.services.ingestion import live_documents
from app.storage.errors import NotFound


def start_session(ctx: ServiceContext) -> Tuple[str, str]:
    """A new anonymous user and its first conversation. Returns (user_id, conversation_id)."""
    user_id = ctx.repos.users.create(tenant_id=ctx.tenant_id)
    return user_id, ctx.repos.conversations.create(user_id, tenant_id=ctx.tenant_id).conversation_id


def new_conversation(ctx: ServiceContext) -> str:
    if not ctx.user_id.strip():
        raise ValueError("the context has no user: call ServiceContext.for_user first")
    return ctx.repos.conversations.create(ctx.user_id, tenant_id=ctx.tenant_id).conversation_id


def require_conversation(ctx: ServiceContext, conversation_id: str) -> None:
    """Raise `NotFound` unless the conversation exists in the tenant and belongs to the context's user: one of another
    tenant or user is "not found", never readable or writable. For callers with no session, such as the API."""
    if conversation_id.strip():
        found = ctx.repos.conversations.get(conversation_id, tenant_id=ctx.tenant_id)
        if found is not None and found.user_id == ctx.user_id:
            return
    raise NotFound(f"conversation {conversation_id!r} not found")


def history(ctx: ServiceContext, conversation_id: str) -> List[Dict[str, Any]]:
    """The tenant's messages of the conversation, oldest first; empty when it is unknown."""
    return [{"id": m.message_id, "role": m.role, "content": m.content, "created_at": m.created_at}
            for m in ctx.repos.conversations.list_messages(conversation_id, tenant_id=ctx.tenant_id)]


def answer_question(ctx: ServiceContext, conversation_id: str, query: str, document_ids: Sequence[str]) -> str:
    """Answer a question about the workspace's documents and save the exchange.

    Raises `ValueError` for a blank question, `NotFound` for a conversation the tenant does not have and `NoDocuments`
    when none of the ids is a live document of the tenant, all before any retrieval or model call; `AnswerFailed` when
    retrieval or generation fails. The question and the answer are saved together or not at all.
    """
    if not query or not query.strip():
        raise ValueError("La domanda non può essere vuota.")
    if ctx.repos.conversations.get(conversation_id, tenant_id=ctx.tenant_id) is None:
        raise NotFound(f"conversation {conversation_id!r} not found")
    docs = live_documents(ctx, document_ids)
    if not docs:
        raise NoDocuments("Prima carica almeno un documento nella pagina Area Documentale & Pipeline.")
    ids = [d.document_id for d in docs]
    try:
        structured = build_chat_structured_context(load_payload(ctx, ids), [d.filename for d in docs])
        chunks = ctx.index.retrieve(query, ids, RAG_TOP_K, tenant_id=ctx.tenant_id)
        answer = ctx.answers.answer(build_rag_prompt(
            query, chunks, structured_context=structured.text, domain_guidelines=structured.guidelines))
    except Exception as exc:  # noqa: BLE001 - retrieval, prompt and model failures all mean "no answer"
        raise AnswerFailed(str(exc)) from exc
    ctx.repos.conversations.add_messages(conversation_id, [("user", query), ("assistant", answer)],
                                         tenant_id=ctx.tenant_id)
    return answer
