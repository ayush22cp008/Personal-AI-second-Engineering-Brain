from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from app.api.conversation_errors import chat_error_response, database_failure
from app.db.session import CommitUnconfirmed, DatabaseUnavailableError
from app.schemas.chat import AcceptedChat, ChatApiError, ChatResponse, SendChatRequest
from app.services.chat import ChatFault, ChatService, DatabaseInvariantError

CHAT_ERRORS = {code: {"model": ChatApiError} for code in (404, 409, 422, 429, 500, 503)}


def chat_result(operation: Callable[[], AcceptedChat | ChatResponse], *, retry: bool = False):
    try:
        result = operation()
        if isinstance(result, ChatResponse):
            return JSONResponse(status_code=200, content=result.model_dump(mode="json"))
        return result
    except ChatFault as exc:
        return JSONResponse(status_code=exc.http_status, content=exc.error.model_dump(mode="json"))
    except CommitUnconfirmed:
        message = ("Retry outcome is unconfirmed. Reconcile authoritative history before another explicit Retry."
                   if retry else "Request outcome is unconfirmed. Reconcile before retrying with the same key and payload.")
        return chat_error_response("SUBMISSION_OUTCOME_UNKNOWN", message, 503, not retry)
    except (SQLAlchemyError, DatabaseUnavailableError) as exc:
        return database_failure(exc, chat=True)
    except (DatabaseInvariantError, ValueError):
        return chat_error_response("DATABASE_ERROR", "Database operation failed.", 500)


def create_chat_router(service: ChatService) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["chat"])

    @router.post("/chat", status_code=202, response_model=AcceptedChat,
                 responses={200: {"model": ChatResponse}, **CHAT_ERRORS})
    def send_chat(payload: SendChatRequest):
        return chat_result(lambda: service.send(payload.conversation_id, payload.message, payload.idempotency_key))

    @router.post("/messages/{message_id}/retry", status_code=202, response_model=AcceptedChat, responses=CHAT_ERRORS)
    def retry_message(message_id: UUID):
        return chat_result(lambda: service.retry(message_id), retry=True)

    return router
