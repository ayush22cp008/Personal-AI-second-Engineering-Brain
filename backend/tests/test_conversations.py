import logging
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from tests.local_client import LocalTestClient as TestClient
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Conversation, Message
from app.application import create_app as create_application
from app.llm.service import ModelService
from tests.test_chat import FakeModelClient, StepWorkers


def create_app(settings):
    return create_application(settings, ModelService(FakeModelClient(), settings), test_workers=StepWorkers())


def settings(url: str | None = None) -> Settings:
    return Settings(app_name="Test", app_env="production", groq_api_key="", database_url=url)


def assert_error(response, status: int, code: str) -> None:
    assert response.status_code == status
    body = response.json()
    assert set(body) == {"error_code", "message", "retryable", "message_id", "status"}
    assert body["error_code"] == code
    assert body["message_id"] is None
    assert body["status"] is None


@pytest.mark.parametrize(
    "path",
    [
        "/api/v1/conversations?limit=0",
        "/api/v1/conversations?limit=101",
        "/api/v1/conversations?offset=-1",
        "/api/v1/conversations?limit=abc",
        "/api/v1/conversations/not-a-uuid",
    ],
)
def test_invalid_request_is_safe_before_database_access(path: str) -> None:
    with TestClient(create_app(settings())) as client:
        assert_error(client.get(path), 422, "INVALID_REQUEST")


def test_create_validation_and_missing_database() -> None:
    with TestClient(create_app(settings())) as client:
        assert_error(client.post("/api/v1/conversations", json={"unexpected": "private"}), 422, "INVALID_REQUEST")
        assert_error(client.post("/api/v1/conversations"), 422, "INVALID_REQUEST")
        assert_error(client.post("/api/v1/conversations", json={}), 503, "DATABASE_UNAVAILABLE")
        assert_error(client.get(f"/api/v1/conversations/{uuid4()}"), 503, "DATABASE_UNAVAILABLE")
        assert client.get("/api/v1/health").status_code == 200


def test_database_error_does_not_expose_details(monkeypatch, caplog) -> None:
    def fail_engine(*args, **kwargs):
        raise OperationalError("private SQL", {}, Exception("private credentials and message"))

    monkeypatch.setattr("app.db.session.create_engine", fail_engine)
    with caplog.at_level(logging.WARNING), TestClient(create_app(settings("postgresql+psycopg://localhost/test"))) as client:
        response = client.get("/api/v1/conversations")
    assert_error(response, 503, "DATABASE_UNAVAILABLE")
    assert "private" not in response.text
    assert "private" not in caplog.text
    assert "OperationalError" in caplog.text


def test_unexpected_database_error_is_safe(monkeypatch, caplog) -> None:
    def fail_engine(*args, **kwargs):
        raise SQLAlchemyError("private details")

    monkeypatch.setattr("app.db.session.create_engine", fail_engine)
    with caplog.at_level(logging.WARNING), TestClient(create_app(settings("postgresql+psycopg://localhost/test"))) as client:
        response = client.get("/api/v1/conversations")
    assert_error(response, 500, "DATABASE_ERROR")
    assert "private" not in response.text
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    "url",
    ["private-invalid-url", "postgresql+psycopg://localhost:private-port/test", "private-dialect://localhost/test"],
)
def test_invalid_database_url_returns_safe_503(url, caplog) -> None:
    with caplog.at_level(logging.WARNING), TestClient(
        create_app(settings(url)), raise_server_exceptions=False
    ) as client:
        assert client.get("/api/v1/health").status_code == 200
        response = client.get("/api/v1/conversations")
    assert_error(response, 503, "DATABASE_UNAVAILABLE")
    assert response.json()["retryable"] is True
    assert "private" not in response.text
    assert "private" not in caplog.text


def test_database_pool_timeout_returns_safe_503(monkeypatch, caplog) -> None:
    def fail_checkout(session, *args, **kwargs):
        raise PoolTimeoutError("private pool details")

    monkeypatch.setattr(Session, "execute", fail_checkout)
    url = "postgresql+psycopg://localhost/test"
    with caplog.at_level(logging.WARNING), TestClient(create_app(settings(url))) as client:
        response = client.get("/api/v1/conversations")
    assert_error(response, 503, "DATABASE_UNAVAILABLE")
    assert response.json()["retryable"] is True
    assert "private" not in response.text
    assert "private" not in caplog.text


def test_postgres_conversations_and_app_recreation(isolated_database) -> None:
    url, engine, owned_ids = isolated_database
    stamp = datetime(2026, 12, 29, 12, tzinfo=timezone.utc)
    with TestClient(create_app(settings(url))) as client:
        for _ in range(2):
            response = client.post("/api/v1/conversations", json={})
            if response.status_code == 201:
                owned_ids.append(UUID(response.json()["id"]))
            assert response.status_code == 201
            assert set(response.json()) == {"id", "created_at", "updated_at"}
        empty = client.get(f"/api/v1/conversations/{owned_ids[1]}").json()
        assert empty["messages"] == []
        assert_error(client.get(f"/api/v1/conversations/{uuid4()}"), 404, "CONVERSATION_NOT_FOUND")

    user_id, assistant_id = uuid4(), uuid4()
    with Session(engine) as session, session.begin():
        for conversation_id in owned_ids:
            session.get(Conversation, conversation_id).updated_at = stamp
        session.add(Message(id=user_id, conversation_id=owned_ids[0], role="user",
                            content="test user", status="COMPLETED", created_at=stamp))
        session.flush()
        session.add(Message(id=assistant_id, conversation_id=owned_ids[0], role="assistant",
                            content="test reply", status="COMPLETED", created_at=stamp,
                            in_reply_to_message_id=user_id))

    rolled_back_id = uuid4()
    with pytest.raises(RuntimeError), Session(engine) as session, session.begin():
        session.add(Conversation(id=rolled_back_id))
        session.flush()
        raise RuntimeError("rollback test")
    with Session(engine) as session:
        assert session.get(Conversation, rolled_back_id) is None

    with TestClient(create_app(settings(url))) as client:
        listing = client.get("/api/v1/conversations").json()
        assert listing["limit"] == 20 and listing["offset"] == 0
        assert [UUID(item["id"]) for item in listing["items"]] == sorted(owned_ids, reverse=True)
        assert all(set(item) == {"id", "created_at", "updated_at", "message_count"} for item in listing["items"])
        counts = {UUID(item["id"]): item["message_count"] for item in listing["items"]}
        assert counts == {owned_ids[0]: 2, owned_ids[1]: 0}
        page = client.get("/api/v1/conversations?limit=1&offset=1").json()
        assert len(page["items"]) == 1 and page["items"][0] == listing["items"][1]
        history = client.get(f"/api/v1/conversations/{owned_ids[0]}").json()["messages"]
        assert [UUID(item["id"]) for item in history] == sorted([user_id, assistant_id])
        messages = {item["role"]: item for item in history}
        assert set(messages["user"]) == {"id", "role", "content", "status", "created_at", "in_reply_to_message_id",
                                          "idempotency_key", "work_state", "retry_eligible", "failure"}
        for message in messages.values():
            assert message["idempotency_key"] is None and message["work_state"] is None
            assert message["failure"] is None and message["retry_eligible"] is False
        assert messages["user"]["content"] == "test user"
        assert messages["assistant"]["in_reply_to_message_id"] == str(user_id)
        assert messages["assistant"]["status"] == "COMPLETED"
