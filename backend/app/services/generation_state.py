from datetime import datetime, timedelta

from app.db.models import Message
from app.schemas.chat import AcceptedChat
from app.schemas.conversations import FailureInfo, MessageResponse, WorkState

PROCESSING_LEASE = timedelta(seconds=150)
QUEUE_LIMIT = 5
MAX_SEQUENCE = 2**63 - 1


def work_state(message: Message, now: datetime) -> WorkState | None:
    if message.role != "user":
        return None
    if message.status == "PENDING":
        return "QUEUED"
    if message.status == "PROCESSING":
        if message.generation_attempt_id is None and message.processing_started_at is None:
            return "RECOVERY_QUEUED"
        if message.generation_attempt_id is not None and message.processing_started_at is not None:
            return "RECOVERY_REQUIRED" if now - message.processing_started_at >= PROCESSING_LEASE else "RUNNING"
        # A half-null owner is corruption, not a recovery marker.
        raise ValueError("Invalid generation owner state.")
    return None


def failure_info(message: Message) -> FailureInfo | None:
    if message.role == "user" and message.status == "FAILED" and message.failure_code is not None:
        return FailureInfo(code=message.failure_code, provider_retryable=message.failure_retryable)
    return None


def retry_eligible(message: Message, state: WorkState | None) -> bool:
    return message.role == "user" and (message.status == "FAILED" or state == "RECOVERY_REQUIRED")


def accepted(message: Message, now: datetime) -> AcceptedChat:
    state = work_state(message, now)
    return AcceptedChat(
        conversation_id=message.conversation_id, message_id=message.id,
        idempotency_key=message.idempotency_key, status=message.status,
        work_state=state, retry_eligible=retry_eligible(message, state), created_at=message.created_at,
    )


def history_message(message: Message, now: datetime) -> MessageResponse:
    state = work_state(message, now)
    return MessageResponse(
        id=message.id, role=message.role, content=message.content, status=message.status,
        created_at=message.created_at, in_reply_to_message_id=message.in_reply_to_message_id,
        idempotency_key=message.idempotency_key, work_state=state,
        retry_eligible=retry_eligible(message, state), failure=failure_info(message),
    )
