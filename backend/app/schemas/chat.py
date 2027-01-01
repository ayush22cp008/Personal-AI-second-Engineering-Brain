from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator

from app.schemas.conversations import ApiError, FailureInfo, StoredModel, WorkState


class SendChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    conversation_id: UUID
    idempotency_key: UUID
    message: Annotated[
        str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=4000)
    ]

    @field_validator("message")
    @classmethod
    def reject_nul(cls, message: str) -> str:
        if "\x00" in message:
            raise ValueError("Message must not contain NUL.")
        return message


class CompletedUserMessage(StoredModel):
    id: UUID
    role: Literal["user"]
    content: str
    status: Literal["COMPLETED"]
    created_at: datetime


class CompletedAssistantMessage(StoredModel):
    id: UUID
    role: Literal["assistant"]
    content: str
    status: Literal["COMPLETED"]
    created_at: datetime
    in_reply_to_message_id: UUID


class ChatResponse(BaseModel):
    user_message: CompletedUserMessage
    assistant_message: CompletedAssistantMessage


class AcceptedChat(StoredModel):
    conversation_id: UUID
    message_id: UUID
    idempotency_key: UUID | None
    status: Literal["PENDING", "PROCESSING"]
    work_state: WorkState
    retry_eligible: bool
    created_at: datetime


class ChatApiError(ApiError):
    status: Literal["PENDING", "PROCESSING", "COMPLETED", "FAILED"] | None = None
    retry_eligible: bool | None = None
    failure: FailureInfo | None = None
