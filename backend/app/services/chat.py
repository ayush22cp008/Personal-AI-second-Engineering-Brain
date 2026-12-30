from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import Message
from app.db.session import DatabaseManager, DatabaseUnavailableError
from app.llm.service import ModelService, generate_single_turn
from app.llm.types import ModelError, ModelErrorCode
from app.repositories.chat import ChatRepository
from app.repositories.conversations import ConversationRepository
from app.schemas.chat import ChatResponse, CompletedAssistantMessage, CompletedUserMessage
from app.services.conversations import ConversationNotFoundError


class MessageNotFoundError(Exception):
    pass


class MessageStateConflict(Exception):
    def __init__(self, message_id: UUID, status: str | None) -> None:
        self.message_id = message_id
        self.status = status


class ChatGenerationFailed(Exception):
    def __init__(self, message_id: UUID, code: ModelErrorCode, retryable: bool) -> None:
        self.message_id = message_id
        self.code = code
        self.retryable = retryable


class ChatPersistenceError(Exception):
    def __init__(self, message_id: UUID, cause: SQLAlchemyError | DatabaseUnavailableError) -> None:
        self.message_id = message_id
        self.cause = cause


class ChatService:
    def __init__(self, database: DatabaseManager, model_service_factory: Callable[[], ModelService]) -> None:
        self.database = database
        self.model_service_factory = model_service_factory

    @contextmanager
    def _transaction(self, message_id: UUID | None = None) -> Iterator[Session]:
        try:
            with self.database.session() as session, session.begin():
                yield session
        except (SQLAlchemyError, DatabaseUnavailableError) as exc:
            if message_id is None:
                raise
            # The user row is committed, but the latest transition may be unconfirmed.
            raise ChatPersistenceError(message_id, exc) from None

    def send(self, conversation_id: UUID, content: str) -> ChatResponse:
        with self._transaction() as session:
            conversations = ConversationRepository(session)
            if conversations.get(conversation_id) is None:
                raise ConversationNotFoundError()
            message_id = ChatRepository(session).add_pending(conversation_id, content).id
            conversations.touch(conversation_id)

        attempt_id = uuid4()
        with self._transaction(message_id) as session:
            messages = ChatRepository(session)
            if not messages.claim_pending(message_id, attempt_id):
                raise MessageStateConflict(message_id, messages.user_status(message_id))
            ConversationRepository(session).touch(conversation_id)

        return self._generate(message_id, attempt_id, content)

    def retry(self, message_id: UUID) -> ChatResponse:
        attempt_id = uuid4()
        with self._transaction() as session:
            messages = ChatRepository(session)
            claimed = messages.claim_retry(message_id, attempt_id)
            if claimed is None:
                status = messages.message_status(message_id)
                if status is None:
                    raise MessageNotFoundError()
                raise MessageStateConflict(message_id, status)
            content = claimed.content
            ConversationRepository(session).touch(claimed.conversation_id)

        return self._generate(message_id, attempt_id, content)

    def _generate(self, message_id: UUID, attempt_id: UUID, content: str) -> ChatResponse:
        try:
            result = generate_single_turn(self.model_service_factory, content)
        except ModelError as exc:
            with self._transaction(message_id) as session:
                self._finish(session, message_id, attempt_id, "FAILED")
            raise ChatGenerationFailed(message_id, exc.code, exc.retryable) from None

        with self._transaction(message_id) as session:
            user = self._finish(session, message_id, attempt_id, "COMPLETED")
            reply = ChatRepository(session).add_reply(user, result.content)
            return ChatResponse(
                user_message=CompletedUserMessage.model_validate(user),
                assistant_message=CompletedAssistantMessage.model_validate(reply),
            )

    @staticmethod
    def _finish(
        session: Session, message_id: UUID, attempt_id: UUID, status: Literal["COMPLETED", "FAILED"]
    ) -> Message:
        messages = ChatRepository(session)
        user = messages.finish_attempt(message_id, attempt_id, status)
        if user is None:
            raise MessageStateConflict(message_id, messages.user_status(message_id))
        ConversationRepository(session).touch(user.conversation_id)
        return user
