from typing import Literal
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db.models import Message


class ChatRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def add_pending(self, conversation_id: UUID, content: str) -> Message:
        message = Message(
            conversation_id=conversation_id, role="user", content=content, status="PENDING"
        )
        self.session.add(message)
        self.session.flush()
        return message

    def claim_pending(self, message_id: UUID, attempt_id: UUID) -> bool:
        statement = (
            update(Message)
            .where(Message.id == message_id, Message.role == "user", Message.status == "PENDING")
            .values(
                status="PROCESSING",
                generation_attempt_id=attempt_id,
                processing_started_at=func.clock_timestamp(),
            )
            .returning(Message.id)
        )
        return self.session.scalar(statement) is not None

    def finish_attempt(
        self, message_id: UUID, attempt_id: UUID, status: Literal["COMPLETED", "FAILED"]
    ) -> Message | None:
        statement = (
            update(Message)
            .where(
                Message.id == message_id,
                Message.role == "user",
                Message.status == "PROCESSING",
                Message.generation_attempt_id == attempt_id,
            )
            .values(status=status)
            .returning(Message)
        )
        return self.session.scalar(statement)

    def add_reply(self, user: Message, content: str) -> Message:
        reply = Message(
            conversation_id=user.conversation_id,
            role="assistant",
            content=content,
            status="COMPLETED",
            in_reply_to_message_id=user.id,
        )
        self.session.add(reply)
        self.session.flush()
        return reply

    def user_status(self, message_id: UUID) -> str | None:
        return self.session.scalar(
            select(Message.status).where(Message.id == message_id, Message.role == "user")
        )
