from uuid import UUID

from app.db.session import DatabaseManager
from app.repositories.conversations import ConversationRepository, MessageRepository
from app.schemas.conversations import (
    ConversationHistory,
    ConversationList,
    ConversationMetadata,
    ConversationResponse,
    MessageResponse,
)


class ConversationNotFoundError(Exception):
    pass


class ConversationService:
    def __init__(self, database: DatabaseManager) -> None:
        self.database = database

    def create(self) -> ConversationResponse:
        with self.database.session() as session, session.begin():
            conversation = ConversationRepository(session).create()
            return ConversationResponse.model_validate(conversation)

    def list(self, limit: int, offset: int) -> ConversationList:
        with self.database.session() as session, session.begin():
            rows = ConversationRepository(session).list(limit, offset)
            items = [
                ConversationMetadata(
                    **ConversationResponse.model_validate(conversation).model_dump(),
                    message_count=count,
                )
                for conversation, count in rows
            ]
            return ConversationList(items=items, limit=limit, offset=offset)

    def get(self, conversation_id: UUID) -> ConversationHistory:
        with self.database.session() as session, session.begin():
            conversation = ConversationRepository(session).get(conversation_id)
            if conversation is None:
                raise ConversationNotFoundError()
            messages = MessageRepository(session).history(conversation_id)
            return ConversationHistory(
                **ConversationResponse.model_validate(conversation).model_dump(),
                messages=[MessageResponse.model_validate(message) for message in messages],
            )
