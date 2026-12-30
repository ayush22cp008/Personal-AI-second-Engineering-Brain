import logging
from collections.abc import Callable

from app.config import Settings
from app.llm.client import ModelClient
from app.llm.prompts import build_single_turn_messages
from app.llm.types import ModelError, ModelErrorCode, ModelRequest, ModelResponse

logger = logging.getLogger(__name__)


class ModelService:
    """Orchestrates prompt construction and provider-independent ModelClient execution."""

    def __init__(self, client: ModelClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings

    def generate_single_turn(self, user_message: str) -> ModelResponse:
        try:
            messages = build_single_turn_messages(user_message)
        except ValueError as exc:
            raise ModelError(
                ModelErrorCode.INVALID_REQUEST,
                str(exc),
                retryable=False,
                status_code=400,
            ) from exc

        request = ModelRequest(
            messages=messages,
            model=self._settings.groq_model,
            max_output_tokens=self._settings.model_max_output_tokens,
            timeout_seconds=self._settings.model_timeout_seconds,
            max_total_duration_seconds=self._settings.model_max_total_duration_seconds,
            reasoning_effort=self._settings.model_reasoning_effort,  # type: ignore[arg-type]
        )
        return self._client.generate(request)


def generate_single_turn(
    service_factory: Callable[[], ModelService], user_message: str
) -> ModelResponse:
    """Normalize unexpected failures inside the shared model invocation boundary."""
    try:
        service = service_factory()
    except ModelError:
        raise
    except Exception as exc:
        logger.warning("Model service initialization failed: %s", type(exc).__name__)
        raise ModelError(
            ModelErrorCode.CONFIGURATION_ERROR, "Model service initialization failed.", status_code=500
        ) from None

    try:
        result = service.generate_single_turn(user_message)
        if "\x00" in result.content:
            raise ModelError(
                ModelErrorCode.PROVIDER_ERROR, "Model provider returned invalid content.", status_code=502
            )
        return result
    except ModelError:
        raise
    except Exception as exc:
        logger.warning("Unexpected model invocation failure: %s", type(exc).__name__)
        raise ModelError(
            ModelErrorCode.PROVIDER_ERROR, "Model generation failed.", status_code=502
        ) from None
