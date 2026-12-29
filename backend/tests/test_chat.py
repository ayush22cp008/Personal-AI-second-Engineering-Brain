import logging
from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import Conversation, Message
from app.llm.service import ModelService
from app.llm.types import ModelError, ModelErrorCode, ModelRequest, ModelResponse
from app.main import create_app
from app.repositories.chat import ChatRepository


class FakeModelClient:
    def __init__(self, on_generate=None):
        self.requests: list[ModelRequest] = []
        self.on_generate = on_generate

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.on_generate is not None:
            self.on_generate()
        return ModelResponse(content="assistant output", model=request.model)


def app_with_fake(model, url=None, mode="production"):
    settings = Settings(app_name="Chat Test", app_env=mode, groq_api_key="", database_url=url)
    return create_app(settings, ModelService(model, settings))


def send(client, conversation_id, message="current message"):
    return client.post("/api/v1/chat", json={"conversation_id": str(conversation_id), "message": message})


def assert_chat_error(response, http_status, code, *, retryable=False, message_id=None, status=None):
    assert response.status_code == http_status
    body = response.json()
    assert set(body) == {"error_code", "message", "retryable", "message_id", "status"}
    assert body["error_code"] == code
    assert body["retryable"] is retryable
    assert body["message_id"] == (str(message_id) if message_id else None)
    assert body["status"] == status


@pytest.mark.parametrize("mode", ["development", "production"])
def test_chat_route_is_available_without_configured_database(mode):
    model = FakeModelClient()
    with TestClient(app_with_fake(model, mode=mode)) as client:
        assert client.get("/api/v1/health").json() == {"status": "ok"}
        response = send(client, uuid4())
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True)
    assert model.requests == []


@pytest.mark.parametrize(
    "body",
    [
        {"conversation_id": "private-invalid-uuid", "message": "private text"},
        {"message": "private text"},
        {"conversation_id": str(uuid4())},
        *[{"conversation_id": str(uuid4()), "message": value} for value in (42, None, " \t\n", " " + "x" * 4001 + " ")],
    ],
)
def test_invalid_chat_is_rejected_before_database_or_model_access(body):
    model = FakeModelClient()
    with TestClient(app_with_fake(model)) as client:
        response = client.post("/api/v1/chat", json=body)
    assert_chat_error(response, 422, "INVALID_REQUEST")
    assert "private" not in response.text
    assert model.requests == []


@pytest.fixture
def chat_database(isolated_database):
    url, engine, owned_ids = isolated_database
    with Session(engine) as session, session.begin():
        conversation = Conversation()
        session.add(conversation)
        session.flush()
        conversation_id = conversation.id
        owned_ids.append(conversation_id)
    return url, engine, conversation_id


def chat_rows(engine, conversation_id):
    with Session(engine) as session:
        return list(session.scalars(select(Message).where(Message.conversation_id == conversation_id)))


def test_chat_unknown_conversation_has_no_side_effects(chat_database):
    url, engine, conversation_id = chat_database
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, uuid4())
    assert_chat_error(response, 404, "CONVERSATION_NOT_FOUND")
    assert model.requests == []
    with Session(engine) as session:
        assert session.scalars(select(Message)).all() == []
        assert session.scalars(select(Conversation.id)).all() == [conversation_id]


def test_chat_commits_pending_and_processing_before_generation(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database
    with Session(engine) as session, session.begin():
        earlier = Message(conversation_id=conversation_id, role="user", status="COMPLETED", content="earlier history")
        session.add(earlier)
        original_updated_at = session.get(Conversation, conversation_id).updated_at

    observed = {}
    original_claim = ChatRepository.claim_pending

    def observe_before_claim(repository, message_id, attempt_id):
        with Session(engine) as independent:
            pending = independent.get(Message, message_id)
            assert pending.status == "PENDING"
            assert pending.generation_attempt_id is None
            assert pending.processing_started_at is None
            observed["pending_time"] = independent.get(Conversation, conversation_id).updated_at
            assert observed["pending_time"] > original_updated_at
        observed.update(message_id=message_id, attempt_id=attempt_id)
        return original_claim(repository, message_id, attempt_id)

    def observe_during_generation():
        assert app.state.database.get_engine().pool.checkedout() == 0
        with Session(engine) as independent:
            processing = independent.get(Message, observed["message_id"])
            assert processing.status == "PROCESSING"
            assert processing.generation_attempt_id == observed["attempt_id"]
            assert processing.processing_started_at is not None
            observed["processing_time"] = independent.get(Conversation, conversation_id).updated_at
            assert observed["processing_time"] > observed["pending_time"]

    monkeypatch.setattr(ChatRepository, "claim_pending", observe_before_claim)
    model = FakeModelClient(observe_during_generation)
    app = app_with_fake(model, url, mode="development")
    expected_text = "x" * 4000
    with TestClient(app) as client:
        response = send(client, conversation_id, " \t" + expected_text + "\n ")
        assert response.status_code == 200
        history = client.get(f"/api/v1/conversations/{conversation_id}").json()
        listing = client.get("/api/v1/conversations").json()["items"]

    assert len(model.requests) == 1
    assert [message.role for message in model.requests[0].messages] == ["system", "user"]
    assert model.requests[0].messages[1].content == expected_text
    pair = response.json()
    assert set(pair) == {"user_message", "assistant_message"}
    user, reply = pair["user_message"], pair["assistant_message"]
    assert set(user) == {"id", "role", "status", "content", "created_at"}
    assert set(reply) == set(user) | {"in_reply_to_message_id"}
    assert user["role"] == "user" and reply["role"] == "assistant"
    assert user["content"] == expected_text and reply["content"] == "assistant output"
    assert user["status"] == reply["status"] == "COMPLETED"
    assert user["id"] == reply["in_reply_to_message_id"] == str(observed["message_id"])
    assert UUID(reply["id"]) != observed["message_id"]
    assert all(datetime.fromisoformat(item["created_at"]).tzinfo == timezone.utc for item in (user, reply))
    assert [message["content"] for message in history["messages"]] == ["earlier history", expected_text, "assistant output"]
    assert history["messages"][2] == reply
    assert datetime.fromisoformat(history["updated_at"]) > observed["processing_time"]
    assert listing[0]["message_count"] == 3


@pytest.mark.parametrize(
    "code, http_status, retryable",
    [
        (ModelErrorCode.RATE_LIMITED, 429, True),
        (ModelErrorCode.TIMEOUT, 504, True),
        (ModelErrorCode.TRANSIENT_FAILURE, 503, True),
        (ModelErrorCode.AUTH_ERROR, 502, False),
        (ModelErrorCode.EMPTY_OUTPUT, 502, False),
        (ModelErrorCode.TRUNCATED_OUTPUT, 502, False),
    ],
)
def test_terminal_model_errors_preserve_and_fail_the_same_user(chat_database, caplog, code, http_status, retryable):
    url, engine, conversation_id = chat_database
    observed = {}

    def fail_generation():
        (processing,) = chat_rows(engine, conversation_id)
        assert processing.status == "PROCESSING"
        observed["id"] = processing.id
        raise ModelError(code, "private diagnostics", retryable=retryable, status_code=401)

    model = FakeModelClient(fail_generation)
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id, " private input ")
    (user,) = chat_rows(engine, conversation_id)
    assert user.id == observed["id"] and user.role == "user" and user.content == "private input"
    assert user.status == "FAILED"
    assert_chat_error(response, http_status, code.value, retryable=retryable, message_id=user.id, status="FAILED")
    assert "private" not in response.text and "private" not in caplog.text
    assert len(model.requests) == 1


def test_lazy_model_factory_configuration_error_is_persisted(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database

    def fail_factory(**kwargs):
        (processing,) = chat_rows(engine, conversation_id)
        assert processing.status == "PROCESSING"
        raise ModelError(ModelErrorCode.CONFIGURATION_ERROR, "private provider configuration")

    monkeypatch.setattr("app.main.GroqModelClient", fail_factory)
    settings = Settings(app_name="Chat Test", app_env="production", groq_api_key="", database_url=url)
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/health").status_code == 200
        response = send(client, conversation_id)
    (user,) = chat_rows(engine, conversation_id)
    assert user.status == "FAILED"
    assert_chat_error(response, 500, "CONFIGURATION_ERROR", message_id=user.id, status="FAILED")
    assert "private" not in response.text


def test_failed_claim_skips_generation_and_preserves_pending(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database
    monkeypatch.setattr(ChatRepository, "claim_pending", lambda *args: False)
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id)
    (user,) = chat_rows(engine, conversation_id)
    assert user.status == "PENDING" and user.generation_attempt_id is None
    assert_chat_error(response, 409, "MESSAGE_STATE_CONFLICT", message_id=user.id, status="PENDING")
    assert model.requests == []


@pytest.mark.parametrize("model_fails", [False, True])
def test_replaced_attempt_blocks_stale_completion_and_failure(chat_database, model_fails):
    url, engine, conversation_id = chat_database
    next_attempt = uuid4()

    def replace_attempt():
        with Session(engine) as session, session.begin():
            user_id = session.scalar(select(Message.id).where(Message.conversation_id == conversation_id))
            session.execute(update(Message).where(Message.id == user_id).values(generation_attempt_id=next_attempt))
        if model_fails:
            raise ModelError(ModelErrorCode.TIMEOUT, "private detail")

    model = FakeModelClient(replace_attempt)
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id)
    (user,) = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING" and user.generation_attempt_id == next_attempt
    assert_chat_error(response, 409, "MESSAGE_STATE_CONFLICT", message_id=user.id, status="PROCESSING")
    assert len(model.requests) == 1


def test_assistant_insert_failure_rolls_back_completion(chat_database, monkeypatch, caplog):
    url, engine, conversation_id = chat_database
    insert_reply = ChatRepository.add_reply

    def insert_invalid_reply(repository, user, content):
        assert user.status == "COMPLETED"
        return insert_reply(repository, user, None)

    monkeypatch.setattr(ChatRepository, "add_reply", insert_invalid_reply)
    model = FakeModelClient()
    with caplog.at_level(logging.WARNING), TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id, "private input")
    (user,) = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING" and user.generation_attempt_id is not None
    assert_chat_error(response, 500, "DATABASE_ERROR", message_id=user.id)
    assert "IntegrityError" in caplog.text and "23502" in caplog.text
    assert "private" not in response.text and "private" not in caplog.text


def test_database_failure_during_claim_preserves_pending_and_skips_generation(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database

    def unavailable(*args):
        raise OperationalError(None, None, Exception("private database details"))

    monkeypatch.setattr(ChatRepository, "claim_pending", unavailable)
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id)
    (user,) = chat_rows(engine, conversation_id)
    assert user.status == "PENDING"
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True, message_id=user.id)
    assert model.requests == []


def test_failed_state_write_does_not_report_failed(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database

    def fail_generation():
        raise ModelError(ModelErrorCode.TIMEOUT, "private model details")

    def unavailable(*args):
        raise OperationalError(None, None, Exception("private database details"))

    monkeypatch.setattr(ChatRepository, "finish_attempt", unavailable)
    with TestClient(app_with_fake(FakeModelClient(fail_generation), url)) as client:
        response = send(client, conversation_id)
    (user,) = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING"
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True, message_id=user.id)
