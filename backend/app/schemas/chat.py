from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, StringConstraints, field_validator

from app.schemas.conversations import StoredModel


class SendChatRequest(BaseModel):
    conversation_id: UUID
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
