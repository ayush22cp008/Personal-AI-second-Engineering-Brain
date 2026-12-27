import pytest

from app.config import Settings
from app.llm.prompts import build_single_turn_messages
from app.llm.service import ModelService
from app.llm.types import ModelError, ModelErrorCode, ModelRequest, ModelResponse


class FakeClient:
    def __init__(self) -> None:
        self.last_request: ModelRequest | None = None

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.last_request = request
        return ModelResponse(content="hello from fake", model=request.model, finish_reason="stop")


def _settings() -> Settings:
    return Settings(
        app_name="Test App",
        app_env="development",
        groq_api_key="gsk_test",
        groq_model="openai/gpt-oss-120b",
        model_timeout_seconds=15.0,
        model_max_retries=2,
        model_retry_after_cap_seconds=30.0,
        model_max_output_tokens=512,
    )


def test_build_single_turn_messages_separates_roles() -> None:
    msgs = build_single_turn_messages("  Explain recursion  ")

    assert len(msgs) == 2
    assert msgs[0].role == "system"
    assert msgs[1].role == "user"
    assert msgs[1].content == "Explain recursion"


def test_build_single_turn_messages_rejects_empty() -> None:
    with pytest.raises(ValueError):
        build_single_turn_messages("   ")


def test_model_service_passes_approved_model_and_config() -> None:
    fake = FakeClient()
    service = ModelService(client=fake, settings=_settings())

    res = service.generate_single_turn("Say hi")

    assert res.content == "hello from fake"
    assert fake.last_request is not None
    assert fake.last_request.model == "openai/gpt-oss-120b"
    assert fake.last_request.max_output_tokens == 512
    assert fake.last_request.timeout_seconds == 15.0
    assert fake.last_request.reasoning_effort == "medium"
    assert [m.role for m in fake.last_request.messages] == ["system", "user"]


def test_model_service_empty_message_raises_normalized_error() -> None:
    fake = FakeClient()
    service = ModelService(client=fake, settings=_settings())

    with pytest.raises(ModelError) as exc_info:
        service.generate_single_turn("   ")

    assert exc_info.value.code == ModelErrorCode.INVALID_REQUEST
    assert exc_info.value.retryable is False
