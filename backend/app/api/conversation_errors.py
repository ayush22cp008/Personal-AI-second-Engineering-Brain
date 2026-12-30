import logging
import re
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError, SQLAlchemyError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.db.session import DatabaseUnavailableError
from app.schemas.conversations import ApiError
from app.services.chat import ChatPersistenceError
from app.services.conversations import ConversationNotFoundError

logger = logging.getLogger(__name__)


def error_response(
    code: str,
    message: str,
    status_code: int,
    retryable: bool = False,
    *,
    message_id: UUID | None = None,
    message_status: str | None = None,
) -> JSONResponse:
    error = ApiError(
        error_code=code, message=message, retryable=retryable, message_id=message_id, status=message_status
    )
    return JSONResponse(status_code=status_code, content=error.model_dump(mode="json"))


def database_failure(
    exc: SQLAlchemyError | DatabaseUnavailableError, message_id: UUID | None = None
) -> JSONResponse:
    if isinstance(exc, DatabaseUnavailableError):
        return error_response("DATABASE_UNAVAILABLE", "Database unavailable.", 503, True, message_id=message_id)
    original = getattr(exc, "orig", None)
    state = getattr(original, "sqlstate", None) or getattr(original, "pgcode", None)
    safe_state = state if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state) else None
    logger.warning("Database error type=%s sqlstate=%s", type(exc).__name__, safe_state)
    unavailable = (DisconnectionError, InterfaceError, OperationalError, PoolTimeoutError)
    if isinstance(exc, unavailable) or getattr(exc, "connection_invalidated", False):
        return error_response("DATABASE_UNAVAILABLE", "Database unavailable.", 503, True, message_id=message_id)
    return error_response("DATABASE_ERROR", "Database operation failed.", 500, message_id=message_id)


def register_conversation_errors(app: FastAPI) -> None:
    @app.exception_handler(ConversationNotFoundError)
    async def not_found(request: Request, exc: ConversationNotFoundError) -> JSONResponse:
        return error_response("CONVERSATION_NOT_FOUND", "Conversation not found.", 404)

    @app.exception_handler(DatabaseUnavailableError)
    async def not_configured(request: Request, exc: DatabaseUnavailableError) -> JSONResponse:
        return database_failure(exc)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, exc: SQLAlchemyError) -> JSONResponse:
        return database_failure(exc)

    @app.exception_handler(ChatPersistenceError)
    async def chat_database_error(request: Request, exc: ChatPersistenceError) -> JSONResponse:
        return database_failure(exc.cause, exc.message_id)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        path = request.url.path
        is_retry = path.startswith("/api/v1/messages/") and path.endswith("/retry")
        sanitized_paths = {"/api/v1/chat", "/api/v1/conversations", "/api/v1/dev/model-check"}
        if is_retry or path in sanitized_paths or path.startswith("/api/v1/conversations/"):
            return error_response("INVALID_REQUEST", "Invalid request.", 422)

        return await request_validation_exception_handler(request, exc)
