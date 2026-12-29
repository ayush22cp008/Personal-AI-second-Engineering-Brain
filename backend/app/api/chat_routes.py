from fastapi import APIRouter

from app.api.conversation_errors import error_response
from app.llm.types import ModelErrorCode
from app.schemas.chat import ChatResponse, SendChatRequest
from app.schemas.conversations import ApiError
from app.services.chat import ChatGenerationFailed, ChatService, MessageStateConflict

MODEL_HTTP_STATUS = {
    ModelErrorCode.RATE_LIMITED: 429,
    ModelErrorCode.TIMEOUT: 504,
    ModelErrorCode.TRANSIENT_FAILURE: 503,
    ModelErrorCode.CONFIGURATION_ERROR: 500,
}


def create_chat_router(service: ChatService) -> APIRouter:
    router = APIRouter(prefix="/api/v1", tags=["chat"])

    @router.post(
        "/chat",
        response_model=ChatResponse,
        responses={code: {"model": ApiError} for code in (404, 409, 422, 429, 500, 502, 503, 504)},
    )
    def send_chat(payload: SendChatRequest):
        try:
            return service.send(payload.conversation_id, payload.message)
        except MessageStateConflict as exc:
            return error_response(
                "MESSAGE_STATE_CONFLICT",
                "The message changed state during generation.",
                409,
                message_id=exc.message_id,
                message_status=exc.status,
            )
        except ChatGenerationFailed as exc:
            return error_response(
                exc.code.value,
                "Model generation failed.",
                MODEL_HTTP_STATUS.get(exc.code, 502),
                exc.retryable,
                message_id=exc.message_id,
                message_status="FAILED",
            )

    return router
