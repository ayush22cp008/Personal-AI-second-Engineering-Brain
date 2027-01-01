import pytest
from fastapi.testclient import TestClient as RawTestClient

from app.application import create_app
from app.config import Settings
from app.services.conversations import ConversationService
from tests.local_client import LocalTestClient

HEALTH = "/api/v1/health"
CONVERSATIONS = "/api/v1/conversations"
FRONTEND = "http://127.0.0.1:3000"


@pytest.fixture
def browser_client(monkeypatch):
    settings = Settings(app_name="F9 tests", app_env="production", groq_api_key="")
    app = create_app(settings=settings)
    calls = []

    def create(service):
        calls.append(service)
        return {
            "id": "00000000-0000-4000-8000-000000000001",
            "created_at": "2027-01-01T12:00:00Z",
            "updated_at": "2027-01-01T12:00:00Z",
        }

    monkeypatch.setattr(ConversationService, "create", create)
    return LocalTestClient(app), calls


def test_canonical_preflight_and_json_write(browser_client):
    client, calls = browser_client
    preflight = client.options(CONVERSATIONS, headers={
        "Origin": FRONTEND,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == FRONTEND
    assert "access-control-allow-credentials" not in preflight.headers
    assert calls == []
    response = client.post(CONVERSATIONS, json={}, headers={"Origin": FRONTEND})
    assert response.status_code == 201
    assert response.headers["access-control-allow-origin"] == FRONTEND
    assert len(calls) == 1


@pytest.mark.parametrize("origin", ["http://localhost:3000", "http://127.0.0.1:3001", "null"])
def test_unapproved_origins_cannot_mutate(browser_client, origin):
    client, calls = browser_client
    preflight = client.options(CONVERSATIONS, headers={
        "Origin": origin,
        "Access-Control-Request-Method": "POST",
    })
    assert preflight.status_code == 400
    assert "access-control-allow-origin" not in preflight.headers
    response = client.post(CONVERSATIONS, json={}, headers={"Origin": origin})
    assert response.status_code == 403
    assert "access-control-allow-origin" not in response.headers
    assert calls == []


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8001", "example.invalid"])
def test_unapproved_host_rejected_before_preflight_and_route(browser_client, host):
    client, calls = browser_client
    headers = {"Host": host, "Origin": FRONTEND, "Access-Control-Request-Method": "POST"}
    assert client.options(CONVERSATIONS, headers=headers).status_code == 400
    assert client.post(CONVERSATIONS, json={}, headers=headers).status_code == 400
    assert calls == []


def test_browser_json_boundary_and_native_compatibility(browser_client):
    client, calls = browser_client
    assert client.post(CONVERSATIONS, data={"x": "y"}, headers={"Origin": FRONTEND}).status_code == 415
    assert client.post(CONVERSATIONS, json={}, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert calls == []
    assert client.post(CONVERSATIONS, json={}).status_code == 201
    assert client.post(CONVERSATIONS, json={"extra": ""}).status_code == 422
    assert len(calls) == 1


def test_configured_origin_replaces_the_default(monkeypatch):
    monkeypatch.setenv("FRONTEND_ORIGIN", "http://localhost:3001")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    client = LocalTestClient(create_app())
    assert client.get(HEALTH, headers={"Origin": "http://localhost:3001"}).headers[
        "access-control-allow-origin"
    ] == "http://localhost:3001"
    assert "access-control-allow-origin" not in client.get(HEALTH, headers={"Origin": FRONTEND}).headers
    assert RawTestClient(client.app).get(HEALTH).status_code == 400


@pytest.mark.parametrize("origin", ["*", "http://example.invalid:3000", "http://127.0.0.1:3000/"])
def test_invalid_origin_is_rejected(origin):
    with pytest.raises(ValueError):
        Settings(app_name="F9 tests", app_env="production", groq_api_key="", frontend_origin=origin)
