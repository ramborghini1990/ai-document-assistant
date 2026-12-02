"""Document chat. Conversations live in installation-wide tables, so the router is default-tenant only (ADR 0002);
a conversation belongs to the `X-Reviewer-ID` that created it and is "not found" for anyone else."""
from __future__ import annotations

from typing import List

from fastapi import APIRouter

from api.deps import ActorCtx, DefaultTenantOnly
from api.schemas import AnswerOut, AskIn, ConversationOut, MessageOut
from app.services import chat as chat_service

router = APIRouter(prefix="/chat", tags=["chat"], dependencies=[DefaultTenantOnly])


@router.post("/conversations", status_code=201)
def new_conversation(ctx: ActorCtx) -> ConversationOut:
    return ConversationOut(conversation_id=chat_service.new_conversation(ctx))


@router.get("/conversations/{conversation_id}")
def history(conversation_id: str, ctx: ActorCtx) -> List[MessageOut]:
    chat_service.require_conversation(ctx, conversation_id)
    return [MessageOut.model_validate(m) for m in chat_service.history(conversation_id)]


@router.post("/ask")
def ask(body: AskIn, ctx: ActorCtx) -> AnswerOut:
    """Answer from the given documents only (retrieval and structured context are both scoped to them). A failure
    saves neither message of the exchange (502)."""
    chat_service.require_conversation(ctx, body.conversation_id)
    return AnswerOut(answer=chat_service.answer_question(ctx, body.conversation_id, body.question, body.document_ids))
