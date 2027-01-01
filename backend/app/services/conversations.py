from uuid import UUID

from app.db.session import DatabaseManager
from app.repositories.conversations import ConversationRepository, MessageRepository
from app.schemas.conversations import (
    ConversationHistory,
    ConversationList,
    ConversationMetadata,
    ConversationResponse,
)
from app.services.generation_state import history_message


class ConversationNotFoundError(Exception):
    pass


class ConversationService:
    def __init__(self, database: DatabaseManager) -> None:
        self.database = database

    def create(self) -> ConversationResponse:
        with self.database.transaction() as session:
            conversation = ConversationRepository(session).create()
            return ConversationResponse.model_validate(conversation)

    def list(self, limit: int, offset: int) -> ConversationList:
        with self.database.transaction() as session:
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
        with self.database.transaction() as session:
            rows = MessageRepository(session).history_snapshot(conversation_id)
            if not rows:
                raise ConversationNotFoundError()
            return ConversationHistory(
                **ConversationResponse.model_validate(rows[0][0]).model_dump(),
                messages=[history_message(message, now) for _, message, now in rows if message is not None],
            )
