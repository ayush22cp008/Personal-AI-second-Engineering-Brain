from app.config import Settings
from app.llm.client import ModelClient
from app.llm.prompts import build_single_turn_messages
from app.llm.types import ModelError, ModelErrorCode, ModelRequest, ModelResponse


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
