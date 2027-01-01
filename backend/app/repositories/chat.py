from datetime import datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from app.db.models import Conversation, Message

KEY_LOCK_NAMESPACE = 81001
KEY_CONSTRAINT = "uq_messages_idempotency_key"


def key_lock_number(key: UUID) -> int:
    return int.from_bytes(sha256(key.bytes).digest()[:4], "big", signed=True)


def eligible_head():
    owner = aliased(Message)
    earlier = aliased(Message)
    has_owner = exists(select(owner.id).where(
        owner.conversation_id == Message.conversation_id, owner.role == "user", owner.status == "PROCESSING",
    ).correlate(Message))
    has_earlier = exists(select(earlier.id).where(
        earlier.conversation_id == Message.conversation_id, earlier.role == "user", earlier.status == "PENDING",
        earlier.generation_sequence < Message.generation_sequence,
    ).correlate(Message))
    return and_(Message.role == "user", or_(
        and_(Message.status == "PROCESSING", Message.generation_attempt_id.is_(None),
             Message.processing_started_at.is_(None)),
        and_(Message.status == "PENDING", ~has_owner, ~has_earlier),
    ))


class ChatRepository:
    """Queue operations. Mutations require the owning conversation's row lock."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def now(self) -> datetime:
        return self.session.scalar(select(func.clock_timestamp()))

    def lock_key(self, key: UUID) -> None:
        self.session.execute(select(func.pg_advisory_xact_lock(KEY_LOCK_NAMESPACE, key_lock_number(key))))

    def replay(self, key: UUID):
        reply = aliased(Message)
        return self.session.execute(select(Message, reply, func.statement_timestamp()).outerjoin(
            reply, and_(reply.in_reply_to_message_id == Message.id, reply.role == "assistant")
        ).where(Message.idempotency_key == key)).one_or_none()

    def lock_conversation(self, conversation_id: UUID) -> Conversation | None:
        return self.session.scalar(select(Conversation).where(Conversation.id == conversation_id)
                                   .with_for_update().execution_options(populate_existing=True))

    def conversation_id_for_message(self, message_id: UUID) -> UUID | None:
        return self.session.scalar(select(Message.conversation_id).where(Message.id == message_id))

    def message(self, conversation_id: UUID, message_id: UUID) -> Message | None:
        return self.session.scalar(select(Message).where(Message.id == message_id,
            Message.conversation_id == conversation_id).execution_options(populate_existing=True))

    def pending_count(self, conversation_id: UUID) -> int:
        return self.session.scalar(select(func.count()).select_from(Message).where(
            Message.conversation_id == conversation_id, Message.role == "user", Message.status == "PENDING"))

    def add_pending(self, conversation_id: UUID, content: str, key: UUID,
                    sequence: int, now: datetime) -> Message:
        message = Message(conversation_id=conversation_id, role="user", content=content, status="PENDING",
                          idempotency_key=key, generation_sequence=sequence,
                          generation_admitted_at=now, created_at=now)
        self.session.add(message)
        self.session.flush()
        return message

    def _change(self, message: Message, *predicates, **values) -> Message | None:
        return self.session.scalar(update(Message).where(
            Message.id == message.id, Message.conversation_id == message.conversation_id,
            Message.role == "user", *predicates,
        ).values(**values).returning(Message).execution_options(populate_existing=True))

    def readmit_failed(self, message: Message, sequence: int, now: datetime) -> Message | None:
        return self._change(message, Message.status == "FAILED", status="PENDING",
            generation_sequence=sequence, generation_admitted_at=now, generation_attempt_id=None,
            processing_started_at=None, failure_code=None, failure_retryable=None)

    def reserve(self, message: Message, cutoff: datetime) -> Message | None:
        return self._change(message, Message.status == "PROCESSING", Message.generation_attempt_id.is_not(None),
            Message.generation_attempt_id == message.generation_attempt_id, Message.processing_started_at <= cutoff,
            generation_attempt_id=None, processing_started_at=None, failure_code=None, failure_retryable=None)

    def lock_candidate(self) -> UUID | None:
        # One eligible head per conversation. Lock only the conversation, never a message first.
        return self.session.scalar(select(Conversation.id).join(Message, Message.conversation_id == Conversation.id)
            .where(eligible_head()).order_by(Message.generation_admitted_at, Conversation.id, Message.generation_sequence)
            .limit(1).with_for_update(of=Conversation, skip_locked=True))

    def head(self, conversation_id: UUID) -> Message | None:
        return self.session.scalar(select(Message).where(Message.conversation_id == conversation_id, eligible_head())
            .execution_options(populate_existing=True))

    def claim(self, message: Message, attempt_id: UUID, now: datetime) -> Message | None:
        return self._change(message, Message.status == message.status,
            Message.generation_sequence == message.generation_sequence, Message.generation_attempt_id.is_(None),
            Message.processing_started_at.is_(None), status="PROCESSING", generation_attempt_id=attempt_id,
            processing_started_at=now, failure_code=None, failure_retryable=None)

    def finish_attempt(self, conversation_id: UUID, message_id: UUID, attempt_id: UUID,
                       status: str, failure_code: str | None, failure_retryable: bool | None) -> Message | None:
        return self.session.scalar(update(Message).where(
            Message.id == message_id, Message.conversation_id == conversation_id, Message.role == "user",
            Message.status == "PROCESSING", Message.generation_attempt_id == attempt_id,
            Message.generation_attempt_id.is_not(None),
        ).values(status=status, failure_code=failure_code, failure_retryable=failure_retryable)
            .returning(Message).execution_options(populate_existing=True))

    def add_reply(self, user: Message, content: str) -> Message:
        reply = Message(conversation_id=user.conversation_id, role="assistant", content=content,
                        status="COMPLETED", in_reply_to_message_id=user.id, created_at=self.now())
        self.session.add(reply)
        self.session.flush()
        return reply
