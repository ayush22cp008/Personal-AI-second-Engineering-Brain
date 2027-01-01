from collections.abc import Callable
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.db.session import DatabaseManager
from app.repositories.chat import ChatRepository, KEY_CONSTRAINT
from app.repositories.conversations import ConversationRepository
from app.schemas.chat import AcceptedChat, ChatApiError, ChatResponse, CompletedAssistantMessage, CompletedUserMessage
from app.services.generation_state import (
    MAX_SEQUENCE, PROCESSING_LEASE, QUEUE_LIMIT, accepted, failure_info, work_state,
)


class ChatFault(Exception):
    def __init__(self, http_status: int, code: str, message: str, retryable: bool = False, **fields):
        super().__init__(code)
        self.http_status = http_status
        self.error = ChatApiError(error_code=code, message=message, retryable=retryable, **fields)


class DatabaseInvariantError(RuntimeError):
    """An unexpected durable state. Never expose row contents or SQL."""


def named_key_collision(exc: IntegrityError) -> bool:
    original = exc.orig
    return (getattr(original, "sqlstate", None) == "23505"
            and getattr(getattr(original, "diag", None), "constraint_name", None) == KEY_CONSTRAINT)


def next_sequence(conversation) -> int:
    if not 0 <= conversation.last_generation_sequence < MAX_SEQUENCE:
        raise DatabaseInvariantError("Generation counter exhausted or invalid.")
    conversation.last_generation_sequence += 1
    return conversation.last_generation_sequence


class ChatService:
    """Admission and reconciliation only; never invokes the provider."""

    def __init__(self, database: DatabaseManager, workers_available: Callable[[], bool]) -> None:
        self.database = database
        self.workers_available = workers_available

    def _require_workers(self) -> None:
        if not self.workers_available():
            raise ChatFault(503, "WORKERS_UNAVAILABLE", "Generation workers are unavailable. Try again later.", True)

    @staticmethod
    def _check_capacity(repo: ChatRepository, conversation_id: UUID, failed=None) -> None:
        if repo.pending_count(conversation_id) >= QUEUE_LIMIT:
            fields = {} if failed is None else dict(message_id=failed.id, status="FAILED",
                                                   retry_eligible=True, failure=failure_info(failed))
            raise ChatFault(429, "QUEUE_FULL", "Conversation queue is full. Try again later.", True, **fields)

    @staticmethod
    def _replay(row, conversation_id: UUID, content: str) -> AcceptedChat | ChatResponse:
        user, reply, now = row
        if user.conversation_id != conversation_id or user.content != content:
            raise ChatFault(409, "IDEMPOTENCY_CONFLICT", "Submission key is already associated with a different request.")
        if user.role != "user":
            raise DatabaseInvariantError("Invalid key owner.")
        if user.status in ("PENDING", "PROCESSING"):
            return accepted(user, now)
        if user.status == "FAILED":
            raise ChatFault(409, "SUBMISSION_FAILED", "Submission failed. Use Retry to request another generation.",
                            message_id=user.id, status="FAILED", retry_eligible=True, failure=failure_info(user))
        if (user.status != "COMPLETED" or reply is None or reply.role != "assistant"
                or reply.status != "COMPLETED" or reply.conversation_id != user.conversation_id
                or reply.in_reply_to_message_id != user.id):
            raise DatabaseInvariantError("Invalid completed reply association.")
        return ChatResponse(user_message=CompletedUserMessage.model_validate(user),
                            assistant_message=CompletedAssistantMessage.model_validate(reply))

    def send(self, conversation_id: UUID, content: str, key: UUID) -> AcceptedChat | ChatResponse:
        try:
            with self.database.transaction(mutation=True) as session:
                repo = ChatRepository(session)
                repo.lock_key(key)
                row = repo.replay(key)
                if row is not None:
                    return self._replay(row, conversation_id, content)
                conversation = repo.lock_conversation(conversation_id)
                if conversation is None:
                    raise ChatFault(404, "CONVERSATION_NOT_FOUND", "Conversation not found.")
                row = repo.replay(key)
                if row is not None:
                    return self._replay(row, conversation_id, content)
                self._require_workers()
                self._check_capacity(repo, conversation_id)
                now = repo.now()
                sequence = next_sequence(conversation)
                user = repo.add_pending(conversation_id, content, key, sequence, now)
                ConversationRepository(session).touch(conversation_id)
                return accepted(user, now)
        except IntegrityError as exc:
            if not named_key_collision(exc):
                raise
        # Only the named global key constraint may fall back to replay. The original
        # transaction (including counter/touch) is already rolled back.
        with self.database.transaction() as session:
            repo = ChatRepository(session)
            repo.lock_key(key)
            row = repo.replay(key)
            if row is None:
                raise DatabaseInvariantError("Key collision without a durable winner.")
            return self._replay(row, conversation_id, content)

    def retry(self, message_id: UUID) -> AcceptedChat:
        with self.database.transaction(mutation=True) as session:
            repo = ChatRepository(session)
            conversation_id = repo.conversation_id_for_message(message_id)
            conversation = repo.lock_conversation(conversation_id) if conversation_id is not None else None
            message = repo.message(conversation_id, message_id) if conversation is not None else None
            if message is None:
                raise ChatFault(404, "MESSAGE_NOT_FOUND", "Message not found.")
            now = repo.now()
            state = work_state(message, now)
            if message.role == "user" and state in ("QUEUED", "RECOVERY_QUEUED"):
                return accepted(message, now)
            if message.role != "user" or (message.status != "FAILED" and state != "RECOVERY_REQUIRED"):
                raise ChatFault(409, "MESSAGE_STATE_CONFLICT", "Message cannot be retried in its current state.",
                                message_id=message.id, status=message.status, retry_eligible=False)
            self._require_workers()
            if message.status == "FAILED":
                self._check_capacity(repo, conversation_id, message)
                result = repo.readmit_failed(message, next_sequence(conversation), now)
            else:
                result = repo.reserve(message, now - PROCESSING_LEASE)
            if result is None:
                raise DatabaseInvariantError("Locked retry state changed.")
            ConversationRepository(session).touch(conversation_id)
            return accepted(result, now)
