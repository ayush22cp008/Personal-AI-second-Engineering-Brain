from tests.local_client import LocalTestClient as TestClient

from app.config import Settings
from app.application import create_app


def _settings(app_env: str = "production") -> Settings:
    return Settings(
        app_name="Test App",
        app_env=app_env,
        groq_api_key="",
        groq_model="openai/gpt-oss-120b",
        model_timeout_seconds=30.0,
        model_max_retries=2,
        model_retry_after_cap_seconds=30.0,
        model_max_output_tokens=1024,
    )


def test_health_endpoint_returns_ok() -> None:
    app = create_app(settings=_settings("production"))
    client = TestClient(app)

    resp = client.get("/api/v1/health")

    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}
