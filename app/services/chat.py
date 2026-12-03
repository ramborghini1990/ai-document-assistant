"""Document chat (replaces the chat block of the Streamlit module): retrieval and the structured context are both
scoped to the workspace's documents."""
from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from app.ai.prompts import build_chat_structured_context, build_rag_prompt
from app.config import RAG_TOP_K
from app.services import adapters
from app.services.context import ServiceContext
from app.services.errors import AnswerFailed, NoDocuments
from app.services.extraction import load_payload
from app.services.ingestion import live_documents
from app.storage.errors import NotFound


def start_session(ctx: ServiceContext) -> Tuple[str, str]:
    """A new anonymous user and its first conversation. Returns (user_id, conversation_id)."""
    user_id = ctx.repos.users.create(tenant_id=ctx.tenant_id)
    return user_id, adapters.create_conversation(user_id)


def new_conversation(ctx: ServiceContext) -> str:
    if not ctx.user_id.strip():
        raise ValueError("the context has no user: call ServiceContext.for_user first")
    return adapters.create_conversation(ctx.user_id)


def require_conversation(ctx: ServiceContext, conversation_id: str) -> None:
    """Raise `NotFound` unless the conversation exists and belongs to the context's user (a conversation of another
    user is "not found", never readable or writable). For callers with no session, such as the API."""
    if not ctx.user_id.strip() or adapters.conversation_owner(conversation_id) != ctx.user_id:
        raise NotFound(f"conversation {conversation_id!r} not found")


def history(conversation_id: str) -> List[Dict[str, Any]]:
    return adapters.conversation_history(conversation_id)


def answer_question(ctx: ServiceContext, conversation_id: str, query: str, document_ids: Sequence[str]) -> str:
    """Answer a question about the workspace's documents and save the exchange.

    Raises `ValueError` for a blank question and `NoDocuments` when none of the ids is a live document of the tenant,
    both before any retrieval or model call; `AnswerFailed` when retrieval or generation fails, in which case neither
    message is saved.
    """
    if not query or not query.strip():
        raise ValueError("La domanda non può essere vuota.")
    docs = live_documents(ctx, document_ids)
    if not docs:
        raise NoDocuments("Prima carica almeno un documento nella pagina Area Documentale & Pipeline.")
    ids = [d.document_id for d in docs]
    try:
        structured = build_chat_structured_context(load_payload(ctx, ids), [d.filename for d in docs])
        chunks = ctx.index.retrieve(query, ids, RAG_TOP_K)
        answer = ctx.answers.answer(build_rag_prompt(
            query, chunks, structured_context=structured.text, domain_guidelines=structured.guidelines))
    except Exception as exc:  # noqa: BLE001 - retrieval, prompt and model failures all mean "no answer"
        raise AnswerFailed(str(exc)) from exc
    adapters.save_message(conversation_id, "user", query)
    adapters.save_message(conversation_id, "assistant", answer)
    return answer
