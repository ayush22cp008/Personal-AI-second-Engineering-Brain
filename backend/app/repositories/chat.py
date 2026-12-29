from datetime import timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from app.db.models import Message

PENDING_RECOVERY_AGE = timedelta(seconds=30)
PROCESSING_LEASE = timedelta(seconds=150)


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

    def claim_retry(self, message_id: UUID, attempt_id: UUID) -> Message | None:
        now = func.statement_timestamp()
        eligible = or_(
            Message.status == "FAILED",
            and_(Message.status == "PENDING", Message.created_at <= now - PENDING_RECOVERY_AGE),
            and_(
                Message.status == "PROCESSING",
                func.isfinite(Message.processing_started_at),
                Message.processing_started_at <= now - PROCESSING_LEASE,
            ),
        )
        statement = (
            update(Message)
            .where(Message.id == message_id, Message.role == "user", eligible)
            .values(
                status="PROCESSING",
                generation_attempt_id=attempt_id,
                processing_started_at=func.clock_timestamp(),
            )
            .returning(Message)
        )
        return self.session.scalar(statement)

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

    def message_status(self, message_id: UUID) -> str | None:
        return self.session.scalar(select(Message.status).where(Message.id == message_id))
