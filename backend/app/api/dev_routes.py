from typing import Callable, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.llm.service import ModelService, generate_single_turn
from app.llm.types import ModelError
from app.schemas.conversations import ApiError


class DevModelCheckRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)


class DevModelCheckUsage(BaseModel):
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None


class DevModelCheckResponse(BaseModel):
    content: str
    model: str
    finish_reason: Optional[str] = None
    usage: Optional[DevModelCheckUsage] = None


def create_dev_router(service_factory: Callable[[], ModelService]) -> APIRouter:
    """Create the stateless, local-development-only model integration route."""
    router = APIRouter(prefix="/api/v1/dev", tags=["dev"])

    @router.post(
        "/model-check", response_model=DevModelCheckResponse, responses={422: {"model": ApiError}}
    )
    def model_check(payload: DevModelCheckRequest) -> DevModelCheckResponse:
        try:
            result = generate_single_turn(service_factory, payload.message)
        except ModelError as exc:
            http_status = exc.status_code if exc.status_code and 400 <= exc.status_code < 600 else 502
            raise HTTPException(
                status_code=http_status,
                detail={
                    "error_code": exc.code.value,
                    "message": exc.message,
                    "retryable": exc.retryable,
                },
            ) from None

        usage = None
        if result.usage is not None:
            usage = DevModelCheckUsage(
                prompt_tokens=result.usage.prompt_tokens,
                completion_tokens=result.usage.completion_tokens,
                total_tokens=result.usage.total_tokens,
            )

        return DevModelCheckResponse(
            content=result.content,
            model=result.model,
            finish_reason=result.finish_reason,
            usage=usage,
        )

    return router
