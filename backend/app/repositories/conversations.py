from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models import Conversation, Message


class ConversationRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def create(self) -> Conversation:
        conversation = Conversation()
        self.session.add(conversation)
        self.session.flush()
        return conversation

    def get(self, conversation_id: UUID) -> Conversation | None:
        return self.session.get(Conversation, conversation_id)

    def touch(self, conversation_id: UUID) -> None:
        self.session.execute(
            update(Conversation)
            .where(Conversation.id == conversation_id)
            .values(updated_at=func.greatest(Conversation.updated_at, func.clock_timestamp()))
        )

    def list(self, limit: int, offset: int) -> list[tuple[Conversation, int]]:
        count = (
            select(func.count(Message.id))
            .where(Message.conversation_id == Conversation.id)
            .correlate(Conversation)
            .scalar_subquery()
        )
        statement = (
            select(Conversation, count)
            .order_by(Conversation.updated_at.desc(), Conversation.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return [(conversation, total) for conversation, total in self.session.execute(statement)]


class MessageRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def history(self, conversation_id: UUID) -> list[Message]:
        statement = (
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.asc(), Message.id.asc())
        )
        return list(self.session.scalars(statement))

    def history_snapshot(self, conversation_id: UUID):
        # One committed statement snapshot for conversation metadata, rows and DB time.
        statement = (select(Conversation, Message, func.statement_timestamp())
            .outerjoin(Message, Message.conversation_id == Conversation.id)
            .where(Conversation.id == conversation_id)
            .order_by(Message.created_at.asc(), Message.id.asc()))
        return self.session.execute(statement).all()
