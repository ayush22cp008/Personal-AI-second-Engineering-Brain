from uuid import UUID

from fastapi import APIRouter, Query

from app.schemas.conversations import (
    ConversationHistory,
    ConversationList,
    ConversationResponse,
    CreateConversationRequest,
)
from app.services.conversations import ConversationService

MAX_POSTGRES_OFFSET = 2**63 - 1


def create_conversation_router(service: ConversationService) -> APIRouter:
    router = APIRouter(prefix="/api/v1/conversations", tags=["conversations"])

    @router.post("", status_code=201, response_model=ConversationResponse)
    def create_conversation(payload: CreateConversationRequest) -> ConversationResponse:
        return service.create()

    @router.get("", response_model=ConversationList)
    def list_conversations(
        limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0, le=MAX_POSTGRES_OFFSET)
    ) -> ConversationList:
        return service.list(limit, offset)

    @router.get("/{conversation_id}", response_model=ConversationHistory)
    def get_conversation(conversation_id: UUID) -> ConversationHistory:
        return service.get(conversation_id)

    return router
