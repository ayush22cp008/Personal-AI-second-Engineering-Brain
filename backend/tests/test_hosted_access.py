from dataclasses import replace
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.application import create_app
from app.config import Settings
from app.db.session import DatabaseManager
from app.llm.service import ModelService
from app.llm.types import ModelError, ModelErrorCode, ModelResponse

AUTHORITY = "api.example.test"
ORIGIN = "https://chat.example.test"
TOKEN = "synthetic-hosted-token-for-test-only-0000000000000"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WRITE = {**AUTH, "Origin": ORIGIN, "Content-Type": "application/json"}


def hosted_settings(**overrides):
    base = {
        "app_name": "Hosted fixture", "app_env": "development", "app_mode": "hosted",
        "groq_api_key": "synthetic-key", "frontend_origin": ORIGIN, "hosted_api_authority": AUTHORITY,
        "hosted_gateway_token": TOKEN,
        "database_url": "postgresql+psycopg://synthetic:synthetic@db.example.test/fixture",
    }
    return Settings(**(base | overrides))


@pytest.mark.parametrize("changes", [
    {"app_mode": "invalid"}, {"app_mode": "local", "frontend_origin": "http://127.0.0.1:3000"},
    {"frontend_origin": "http://chat.example.test"}, {"frontend_origin": ORIGIN + "/"},
    {"hosted_api_authority": ""}, {"hosted_api_authority": "unapproved.example.test/path"},
    {"hosted_api_authority": "chat.example.test"}, {"hosted_gateway_token": ""},
    {"hosted_gateway_token": TOKEN + "\n"}, {"database_url": None},
    {"database_url": "sqlite:///file.db"}, {"groq_api_key": ""},
])
def test_hosted_settings_fail_closed(changes):
    with pytest.raises(ValueError):
        hosted_settings(**changes)


def test_hosted_denials_precede_database_and_provider(monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unauthorized request entered the database or provider")

    monkeypatch.setattr(DatabaseManager, "get_engine", unexpected)
    app = create_app(settings=hosted_settings(), test_model_factory=unexpected)
    client = TestClient(app, base_url=f"https://{AUTHORITY}")
    denied = [
        client.get("/api/v1/conversations"),
        client.post("/api/v1/chat", json={}, headers={"Origin": ORIGIN, "X-Forwarded-Host": AUTHORITY}),
        client.get("/api/v1/conversations", headers={"Authorization": "Bearer invalid"}),
        client.get("/api/v1/conversations", headers=[*AUTH.items(), *AUTH.items()]),
    ]
    for response in denied:
        assert response.status_code == 401
        assert response.headers["cache-control"] == "no-store"
        assert TOKEN not in response.text
    assert client.get("/api/v1/health", headers={"Host": "other.example.test",
                                                  "X-Forwarded-Host": AUTHORITY}).status_code == 400
    public = client.get("/api/v1/health")
    assert public.json() == {"status": "ok"}
    assert public.headers["cache-control"] == "no-store"
    assert client.post("/api/v1/conversations", headers=AUTH, json={}).status_code == 403
    bad_origin = WRITE | {"Origin": "https://other.example.test"}
    assert client.post("/api/v1/conversations", headers=bad_origin, json={}).status_code == 403
    bad_type = WRITE | {"Content-Type": "text/plain"}
    assert client.post("/api/v1/conversations", headers=bad_type, content="{}").status_code == 415
    for path in ("/docs", "/redoc", "/openapi.json", "/api/v1/dev/model-check"):
        assert client.get(path, headers=AUTH).status_code == 404
    assert client.post("/api/v1/dev/model-check", headers=WRITE, json={}).status_code == 404
    assert "access-control-allow-origin" not in client.get("/api/v1/health", headers={"Origin": ORIGIN}).headers


def test_hosted_synthetic_chat_and_bodyless_retry(isolated_database):
    url, _, owned = isolated_database
    settings = replace(hosted_settings(), database_url=url)
    generated = []

    class FakeClient:
        def generate(self, request):
            generated.append(request.messages[-1].content)
            if len(generated) == 1:
                raise ModelError(ModelErrorCode.TIMEOUT, "synthetic private error", retryable=False)
            return ModelResponse(content="Synthetic hosted reply.", model="hosted-test")

    app = create_app(settings=settings, test_model_factory=lambda: ModelService(FakeClient(), settings))
    owned.worker_cohorts.append(app.state.workers)
    with TestClient(app, base_url=f"https://{AUTHORITY}") as client:
        created = client.post("/api/v1/conversations", headers=WRITE, json={})
        assert created.status_code == 201
        cid = created.json()["id"]
        owned.append(UUID(cid))
        path = f"/api/v1/conversations/{cid}"
        submission = {"conversation_id": cid, "idempotency_key": str(uuid4()), "message": "Hosted fixture"}
        send = client.post("/api/v1/chat", headers=WRITE, json=submission)
        assert send.status_code == 202
        first = send.json()

        def history_with_status(status):
            deadline = monotonic() + 8
            while monotonic() < deadline:
                result = client.get(path, headers=AUTH)
                assert result.status_code == 200
                assert result.headers["cache-control"] == "no-store"
                messages = result.json()["messages"]
                if messages and messages[0]["status"] == status:
                    return messages
                sleep(0.025)
            pytest.fail(f"Synthetic fixture did not reach {status}")

        failed, = history_with_status("FAILED")
        assert failed["id"] == first["message_id"]
        assert failed["failure"] == {"code": "TIMEOUT", "provider_retryable": False}
        replay = client.post("/api/v1/chat", headers=WRITE, json=submission)
        assert replay.status_code == 409 and replay.json()["error_code"] == "SUBMISSION_FAILED"
        assert "synthetic private error" not in replay.text
        retry = client.post(f"/api/v1/messages/{failed['id']}/retry", headers=WRITE)
        assert retry.status_code == 202 and retry.json()["message_id"] == failed["id"]
        user, reply = history_with_status("COMPLETED")
        assert user["id"] == first["message_id"] and user["idempotency_key"] == submission["idempotency_key"]
        assert reply["in_reply_to_message_id"] == user["id"] and reply["content"] == "Synthetic hosted reply."
        assert client.post("/api/v1/chat", headers=WRITE, json=submission).status_code == 200
    assert generated == ["Hosted fixture", "Hosted fixture"]
