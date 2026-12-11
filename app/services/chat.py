"""Document chat (replaces the chat block of the Streamlit module): retrieval and the structured context are both
scoped to the workspace's documents."""
from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

from app.ai.prompts import ContextPageOutOfRange, build_chat_structured_context, build_rag_prompt
from app.config import (RAG_CHUNK_OVERLAP, RAG_CONTEXT_HEADER_ALLOWANCE, RAG_CONTEXT_NOTE_ALLOWANCE, RAG_TOP_K,
                        get_rag_context_settings)
from app.domain.quota import QuotaKind
from app.rag.context_merge import merge_chunks
from app.services import quota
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


def answer_question(ctx: ServiceContext, conversation_id: str, query: str, document_ids: Sequence[str], *,
                    context_page: int = 1) -> str:
    """Answer a question about the workspace's documents and save the exchange.

    Raises `ValueError` for a blank question, `NotFound` for a conversation the tenant does not have and `NoDocuments`
    when none of the ids is a live document of the tenant, all before any retrieval or model call; `QuotaExceeded` when the
    tenant has no `answer` unit left this month (ADR 0021), also before any retrieval; `AnswerFailed` when
    retrieval or generation fails (the unit is given back). The question and the answer are saved together or not at all.

    A workspace with more indexed chunks than `RAG_LARGE_DOC_CHUNKS` takes the large-document path (ADR 0015): more
    sources, adjacent chunks read as one, and a prompt bounded by `RAG_CONTEXT_MAX_CHARS`, whose note names every source
    left out. `context_page` (1-based) asks for the next sources instead of the best ones. A page that does not exist
    raises `ContextPageOutOfRange` (a `ValueError`) before any model call; a small workspace has the one page.
    """
    if not query or not query.strip():
        raise ValueError("La domanda non può essere vuota.")
    if context_page < 1:
        raise ContextPageOutOfRange(f"context_page must be at least 1 (got {context_page}).")
    if ctx.repos.conversations.get(conversation_id, tenant_id=ctx.tenant_id) is None:
        raise NotFound(f"conversation {conversation_id!r} not found")
    docs = live_documents(ctx, document_ids)
    if not docs:
        raise NoDocuments("Prima carica almeno un documento nella pagina Area Documentale & Pipeline.")
    ids = [d.document_id for d in docs]
    with quota.metered(ctx, QuotaKind.ANSWER):      # the unit covers the embedding of the question; given back on any failure
        try:
            payload = load_payload(ctx, ids)
            names = [d.filename for d in docs]
            settings = get_rag_context_settings()
            indexed = sum(ctx.index.count_chunks(i, tenant_id=ctx.tenant_id) for i in ids)
            if indexed > settings.large_doc_chunks:
                structured = build_chat_structured_context(payload, names, max_chars=settings.structured_max_chars)
                chunks = ctx.index.retrieve(query, ids, settings.large_top_k, tenant_id=ctx.tenant_id)
                passage_cap = (settings.max_chars - settings.structured_max_chars - RAG_CONTEXT_NOTE_ALLOWANCE
                               - RAG_CONTEXT_HEADER_ALLOWANCE)
                passages = merge_chunks(chunks, max_chars=passage_cap, overlap=RAG_CHUNK_OVERLAP)
                prompt = build_rag_prompt(
                    query, [p.as_chunk() for p in passages], structured_context=structured.text,
                    domain_guidelines=structured.guidelines, max_context_chars=settings.max_chars,
                    context_page=context_page)
            else:
                if context_page != 1:
                    raise ContextPageOutOfRange(f"context_page must be 1 for a workspace of this size (got {context_page}).")
                structured = build_chat_structured_context(payload, names)
                chunks = ctx.index.retrieve(query, ids, RAG_TOP_K, tenant_id=ctx.tenant_id)
                prompt = build_rag_prompt(query, chunks, structured_context=structured.text,
                                          domain_guidelines=structured.guidelines)
            answer = ctx.answers.answer(prompt)
        except ContextPageOutOfRange:
            raise
        except Exception as exc:  # noqa: BLE001 - retrieval, prompt and model failures all mean "no answer"
            raise AnswerFailed(str(exc)) from exc
    ctx.repos.conversations.add_messages(conversation_id, [("user", query), ("assistant", answer)],
                                         tenant_id=ctx.tenant_id)
    return answer
