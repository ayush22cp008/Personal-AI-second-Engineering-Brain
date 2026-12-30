from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.api.conversation_errors import error_response
from app.llm.types import ModelErrorCode
from app.schemas.chat import ChatResponse, SendChatRequest
from app.schemas.conversations import ApiError
from app.services.chat import ChatGenerationFailed, ChatService, MessageNotFoundError, MessageStateConflict

MODEL_HTTP_STATUS = {
    ModelErrorCode.RATE_LIMITED: 429,
    ModelErrorCode.TIMEOUT: 504,
    ModelErrorCode.TRANSIENT_FAILURE: 503,
    ModelErrorCode.CONFIGURATION_ERROR: 500,
}

CHAT_ERRORS = {code: {"model": ApiError} for code in (404, 409, 422, 429, 500, 502, 503, 504)}
MANUAL_RETRY_CODES = {ModelErrorCode.RATE_LIMITED, ModelErrorCode.TRANSIENT_FAILURE}


def chat_result(
    operation: Callable[[], ChatResponse], conflict_message: str
) -> ChatResponse | JSONResponse:
    try:
        return operation()
    except MessageNotFoundError:
        return error_response("MESSAGE_NOT_FOUND", "Message not found.", 404)
    except MessageStateConflict as exc:
        return error_response(
            "MESSAGE_STATE_CONFLICT",
            conflict_message,
            409,
            message_id=exc.message_id,
            message_status=exc.status,
        )
    except ChatGenerationFailed as exc:
        return error_response(
            exc.code.value,
            "Model generation failed.",
            MODEL_HTTP_STATUS.get(exc.code, 502),
            exc.retryable or exc.code in MANUAL_RETRY_CODES,
            message_id=exc.message_id,
            message_status="FAILED",
        )


def create_chat_router(service: ChatService) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["chat"])

    @router.post(
        "/chat",
        response_model=ChatResponse,
        responses=CHAT_ERRORS,
    )
    def send_chat(payload: SendChatRequest) -> ChatResponse | JSONResponse:
        return chat_result(
            lambda: service.send(payload.conversation_id, payload.message),
            "The message changed state during generation.",
        )

    @router.post("/messages/{message_id}/retry", response_model=ChatResponse, responses=CHAT_ERRORS)
    def retry_message(message_id: UUID) -> ChatResponse | JSONResponse:
        return chat_result(
            lambda: service.retry(message_id),
            "The message cannot be retried in its current state.",
        )

    return router
