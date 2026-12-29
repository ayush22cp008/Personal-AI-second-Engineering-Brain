import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Conversation, Message
from app.main import create_app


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


@pytest.fixture
def isolated_database():
    url = os.environ.get("TEST_DATABASE_URL") or dotenv_values(
        Path(__file__).resolve().parents[1] / ".env"
    ).get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for isolated PostgreSQL verification")
    try:
        target = make_url(url)
        valid = (
            target.drivername == "postgresql+psycopg"
            and target.host in {"localhost", "127.0.0.1"}
            and target.port == 5433
            and target.database == "personal_ai_brain_test"
            and target.username == "personal_ai_app"
            and not target.query
        )
    except Exception:
        valid = False
    if not valid:
        pytest.fail("Test database URL does not match the approved target", pytrace=False)
    engine = None
    verified = False
    try:
        engine = create_engine(url, hide_parameters=True)
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            identity = connection.execute(text(
                "SELECT current_database(), current_user, inet_server_port(), "
                "current_setting('server_version_num')::int"
            )).one()
            tables = inspect(connection).get_table_names(schema="public")
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            columns = {
                name: {column["name"] for column in inspect(connection).get_columns(name, schema="public")}
                for name in ("conversations", "messages")
            }
            constraints = {
                item["name"]
                for name in ("conversations", "messages")
                for item in (
                    inspect(connection).get_check_constraints(name, schema="public")
                    + inspect(connection).get_foreign_keys(name, schema="public")
                )
            }
            indexes = {
                item["name"]
                for name in ("conversations", "messages")
                for item in inspect(connection).get_indexes(name, schema="public")
            }
            counts = connection.execute(text(
                "SELECT (SELECT count(*) FROM conversations), (SELECT count(*) FROM messages)"
            )).one()
            verified = (
                tuple(identity[:3]) == ("personal_ai_brain_test", "personal_ai_app", 5433)
                and 190000 <= identity[3] < 200000
                and set(tables) == {"alembic_version", "conversations", "messages"}
                and revision == ["0001_initial"]
                and columns["conversations"] == {"id", "created_at", "updated_at"}
                and columns["messages"] == {
                    "id", "conversation_id", "role", "content", "status",
                    "in_reply_to_message_id", "generation_attempt_id",
                    "processing_started_at", "created_at",
                }
                and constraints == {
                    # Revision 0001_initial applies the metadata convention to its named checks.
                    "ck_messages_ck_messages_role", "ck_messages_ck_messages_status",
                    "ck_messages_ck_messages_assistant_status",
                    "ck_messages_ck_messages_reply_association",
                    "fk_messages_conversation_id_conversations",
                    "fk_messages_in_reply_to_message_id_messages",
                }
                and indexes == {
                    "ix_conversations_updated_at", "uq_messages_assistant_in_reply_to",
                    "ix_messages_conversation_created_at_id", "ix_messages_status_processing_started_at",
                }
                and tuple(counts) == (0, 0)
            )
    except Exception:
        verified = False
    if not verified:
        if engine is not None:
            engine.dispose()
        pytest.fail("Read-only test database verification failed or unexpected data exists", pytrace=False)
    owned_ids: list[UUID] = []
    try:
        yield url, engine, owned_ids
    finally:
        try:
            if owned_ids:
                with engine.begin() as connection:
                    connection.execute(delete(Message).where(Message.conversation_id.in_(owned_ids)))
                    connection.execute(delete(Conversation).where(Conversation.id.in_(owned_ids)))
        finally:
            engine.dispose()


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
        assert set(messages["user"]) == {"id", "role", "content", "status", "created_at", "in_reply_to_message_id"}
        assert messages["user"]["content"] == "test user"
        assert messages["assistant"]["in_reply_to_message_id"] == str(user_id)
        assert messages["assistant"]["status"] == "COMPLETED"
