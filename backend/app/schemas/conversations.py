from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, field_validator
from app.llm.types import ModelErrorCode

WorkState = Literal["QUEUED", "RUNNING", "RECOVERY_REQUIRED", "RECOVERY_QUEUED"]


class FailureInfo(BaseModel):
    code: ModelErrorCode
    provider_retryable: bool


class CreateConversationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class StoredModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    @field_validator("*", mode="after")
    @classmethod
    def normalize_timestamps(cls, value):
        if isinstance(value, datetime):
            return value.astimezone(timezone.utc)
        return value


class ConversationResponse(StoredModel):
    id: UUID
    created_at: datetime
    updated_at: datetime


class ConversationMetadata(ConversationResponse):
    message_count: int


class ConversationList(BaseModel):
    items: list[ConversationMetadata]
    limit: int
    offset: int


class MessageResponse(StoredModel):
    id: UUID
    role: Literal["user", "assistant"]
    content: str
    status: Literal["PENDING", "PROCESSING", "COMPLETED", "FAILED"]
    created_at: datetime
    in_reply_to_message_id: UUID | None
    idempotency_key: UUID | None
    work_state: WorkState | None
    retry_eligible: bool
    failure: FailureInfo | None


class ConversationHistory(ConversationResponse):
    messages: list[MessageResponse]


class ApiError(BaseModel):
    error_code: str
    message: str
    retryable: bool
    message_id: UUID | None = None
    status: str | None = None
