from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

from app.db.session import DatabaseManager
from app.llm.service import ModelService, generate_single_turn
from app.llm.types import ModelError, ModelErrorCode
from app.repositories.chat import ChatRepository
from app.repositories.conversations import ConversationRepository
from app.services.chat import DatabaseInvariantError


@dataclass(frozen=True)
class Claim:
    conversation_id: UUID
    message_id: UUID
    attempt_id: UUID
    content: str


class GenerationQueue:
    def __init__(self, database: DatabaseManager) -> None:
        self.database = database

    def claim(self, stopping: Callable[[], bool]) -> Claim | None:
        if stopping():
            return None
        with self.database.transaction(mutation=True) as session:
            repo = ChatRepository(session)
            if stopping():
                return None
            conversation_id = repo.lock_candidate()
            if conversation_id is None or stopping():
                return None
            # READ COMMITTED: re-read the head after acquiring the conversation lock.
            head = repo.head(conversation_id)
            if head is None or stopping():
                return None
            attempt_id = uuid4()
            now = repo.now()
            if stopping():
                return None
            claimed = repo.claim(head, attempt_id, now)
            if claimed is None:
                raise DatabaseInvariantError("Locked generation head changed.")
            ConversationRepository(session).touch(conversation_id)
            return Claim(conversation_id, claimed.id, attempt_id, claimed.content)

    def finish(self, claim: Claim, *, content: str | None = None, failure: ModelError | None = None) -> bool:
        if (content is None) == (failure is None) or claim.attempt_id is None:
            raise DatabaseInvariantError("Invalid generation result.")
        if failure is not None and (not isinstance(failure.code, ModelErrorCode) or type(failure.retryable) is not bool):
            raise DatabaseInvariantError("Invalid normalized model failure.")
        with self.database.transaction(mutation=True) as session:
            repo = ChatRepository(session)
            if repo.lock_conversation(claim.conversation_id) is None:
                return False
            user = repo.finish_attempt(claim.conversation_id, claim.message_id, claim.attempt_id,
                "FAILED" if failure is not None else "COMPLETED",
                failure.code.value if failure is not None else None,
                failure.retryable if failure is not None else None)
            if user is None:
                return False
            if failure is None:
                repo.add_reply(user, content)
            ConversationRepository(session).touch(claim.conversation_id)
            return True

    def run_one(self, stopping: Callable[[], bool], model_factory: Callable[[], ModelService]) -> bool:
        claim = self.claim(stopping)
        if claim is None:
            return False
        # The claim's transaction and session are closed before invoking the model.
        try:
            result = generate_single_turn(model_factory, claim.content)
        except ModelError as exc:
            self.finish(claim, failure=exc)
        else:
            self.finish(claim, content=result.content)
        # Finalization errors propagate to backoff; never re-invoke this attempt.
        return True
