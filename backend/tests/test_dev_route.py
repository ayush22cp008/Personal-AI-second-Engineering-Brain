import pytest
from tests.local_client import LocalTestClient as TestClient

from app.config import Settings
from app.llm.types import ModelError, ModelErrorCode, ModelResponse, ModelUsage
from app.application import create_app


def _settings(app_env: str) -> Settings:
    return Settings(
        app_name="Test App",
        app_env=app_env,
        groq_api_key="gsk_test",
        groq_model="openai/gpt-oss-120b",
        model_timeout_seconds=10.0,
        model_max_retries=2,
        model_retry_after_cap_seconds=30.0,
        model_max_output_tokens=256,
    )


class FakeService:
    def __init__(self, response: ModelResponse | None = None, error: ModelError | None = None) -> None:
        self._response = response
        self._error = error

    def generate_single_turn(self, user_message: str) -> ModelResponse:
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response


@pytest.mark.parametrize("env_value", ["", "production", "staging", "test"])
def test_dev_route_disabled_outside_development(env_value: str) -> None:
    app = create_app(settings=_settings(env_value))
    client = TestClient(app)

    resp = client.post("/api/v1/dev/model-check", json={"message": "hi"})

    assert resp.status_code == 404


def test_dev_route_enabled_in_development_returns_response() -> None:
    service = FakeService(
        response=ModelResponse(
            content="dev reply",
            model="openai/gpt-oss-120b",
            finish_reason="stop",
            usage=ModelUsage(prompt_tokens=4, completion_tokens=2, total_tokens=6),
        )
    )
    app = create_app(settings=_settings("development"), model_service=service)  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.post("/api/v1/dev/model-check", json={"message": "hello"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["content"] == "dev reply"
    assert body["model"] == "openai/gpt-oss-120b"
    assert body["usage"]["total_tokens"] == 6


def test_dev_route_maps_model_error_safely() -> None:
    service = FakeService(
        error=ModelError(
            ModelErrorCode.AUTH_ERROR,
            "Model provider authentication failed.",
            retryable=False,
            status_code=401,
        )
    )
    app = create_app(settings=_settings("development"), model_service=service)  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.post("/api/v1/dev/model-check", json={"message": "hello"})

    assert resp.status_code == 401
    assert resp.json()["detail"] == {
        "error_code": "AUTH_ERROR",
        "message": "Model provider authentication failed.",
        "retryable": False,
    }
