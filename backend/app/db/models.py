import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Conversation(Base):
    __tablename__ = "conversations"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    last_generation_sequence: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default=text("0"),
    )

    __table_args__ = (
        CheckConstraint("last_generation_sequence >= 0", name="last_generation_sequence"),
        Index("ix_conversations_updated_at", "updated_at"),
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    conversation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("conversations.id", name="fk_messages_conversation_id_conversations"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    in_reply_to_message_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("messages.id", name="fk_messages_in_reply_to_message_id_messages"),
        nullable=True,
    )
    generation_attempt_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    processing_started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    idempotency_key: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)
    generation_sequence: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    generation_admitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    failure_retryable: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    __table_args__ = (
        CheckConstraint("role IN ('user', 'assistant')", name="role"),
        CheckConstraint(
            "status IN ('PENDING', 'PROCESSING', 'COMPLETED', 'FAILED')",
            name="status",
        ),
        CheckConstraint(
            "role != 'assistant' OR status = 'COMPLETED'",
            name="assistant_status",
        ),
        CheckConstraint(
            "(role = 'assistant' AND in_reply_to_message_id IS NOT NULL) "
            "OR (role = 'user' AND in_reply_to_message_id IS NULL)",
            name="reply_association",
        ),
        CheckConstraint(
            '(generation_sequence IS NULL AND generation_admitted_at IS NULL OR generation_sequence IS NOT '
            'NULL AND generation_sequence > 0 AND generation_admitted_at IS NOT NULL AND '
            "isfinite(generation_admitted_at)) AND (role <> 'user' OR status <> 'PENDING' AND status <> "
            "'PROCESSING' OR generation_sequence IS NOT NULL) AND (role <> 'assistant' OR idempotency_key "
            'IS NULL AND generation_sequence IS NULL AND generation_admitted_at IS NULL AND failure_code '
            "IS NULL AND failure_retryable IS NULL) AND (idempotency_key IS NULL OR role = 'user' AND "
            'generation_sequence IS NOT NULL)',
            name="generation_admission",
        ),
        CheckConstraint(
            "(status <> 'PENDING' OR generation_attempt_id IS NULL AND processing_started_at IS NULL) AND "
            "(status <> 'PROCESSING' OR generation_attempt_id IS NULL AND processing_started_at IS NULL OR "
            'generation_attempt_id IS NOT NULL AND processing_started_at IS NOT NULL AND '
            'isfinite(processing_started_at))',
            name="active_fields",
        ),
        CheckConstraint(
            "(failure_code IS NULL AND failure_retryable IS NULL OR role = 'user' AND status = 'FAILED' "
            "AND failure_code IS NOT NULL AND failure_code IN ('CONFIGURATION_ERROR', 'AUTH_ERROR', "
            "'INVALID_REQUEST', 'RATE_LIMITED', 'TIMEOUT', 'TRANSIENT_FAILURE', 'EMPTY_OUTPUT', "
            "'TRUNCATED_OUTPUT', 'PROVIDER_ERROR') AND failure_retryable IS NOT NULL) AND (role <> 'user' "
            "OR status <> 'FAILED' OR generation_sequence IS NULL OR failure_code IS NOT NULL AND "
            'failure_retryable IS NOT NULL)',
            name="failure_metadata",
        ),
        UniqueConstraint("idempotency_key", name="uq_messages_idempotency_key"),
        Index(
            "uq_messages_generation_sequence", "conversation_id", "generation_sequence",
            unique=True, postgresql_where=text("generation_sequence IS NOT NULL"),
        ),
        Index(
            "uq_messages_conversation_processing", "conversation_id",
            unique=True, postgresql_where=text("role = 'user' AND status = 'PROCESSING'"),
        ),
        Index(
            "ix_messages_generation_head", "conversation_id", "generation_sequence",
            postgresql_where=text("role = 'user' AND status IN ('PENDING', 'PROCESSING')"),
        ),
        Index(
            "uq_messages_assistant_in_reply_to",
            "in_reply_to_message_id",
            unique=True,
            postgresql_where=text("role = 'assistant'"),
        ),
        Index(
            "ix_messages_conversation_created_at_id",
            "conversation_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_messages_status_processing_started_at",
            "status",
            "processing_started_at",
        ),
    )
