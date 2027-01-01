from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from tests.local_client import LocalTestClient as TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.application import create_app
from app.config import Settings
from app.db.models import Conversation, Message
from app.db.session import CommitUnconfirmed, DatabaseManager
from app.llm.service import ModelService
from app.llm.types import ModelError, ModelErrorCode, ModelRequest, ModelResponse
from app.repositories.chat import ChatRepository
from app.services.generation_queue import GenerationQueue


class FakeModelClient:
    def __init__(self, on_generate=None):
        self.requests: list[ModelRequest] = []
        self.on_generate = on_generate

    def generate(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if self.on_generate is not None:
            self.on_generate()
        return ModelResponse(content="assistant output", model=request.model)


class StepWorkers:
    """Explicit test-only lifecycle; queue progress is driven by a separate manager."""
    def __init__(self):
        self.live = False

    def start(self):
        self.live = True

    def stop(self):
        self.live = False

    def available(self):
        return self.live


def app_with_fake(model, url=None, mode="production", *, real_workers=False, factory=None):
    settings = Settings(app_name="Chat Test", app_env=mode, groq_api_key="", database_url=url)
    service = ModelService(model, settings)
    app = create_app(settings, service, test_workers=None if real_workers else StepWorkers(),
                     test_model_factory=factory)
    app.state.test_factory = factory or (lambda: service)
    return app


def send(client, conversation_id, message="current message", key=None):
    return client.post("/api/v1/chat", json={"conversation_id": str(conversation_id), "message": message,
                                            "idempotency_key": str(key or uuid4())})


def assert_chat_error(response, http_status, code, *, retryable=False, message_id=None, status=None,
                      retry_eligible=None, failure=None):
    assert response.status_code == http_status
    body = response.json()
    assert set(body) == {"error_code", "message", "retryable", "message_id", "status", "retry_eligible", "failure"}
    assert body["error_code"] == code
    assert body["retryable"] is retryable
    assert body["message_id"] == (str(message_id) if message_id else None)
    assert body["status"] == status
    assert body["retry_eligible"] is retry_eligible
    assert body["failure"] == failure


def step(app, url, *, manager=None):
    db = manager or DatabaseManager(url)
    try:
        return GenerationQueue(db).run_one(lambda: False, app.state.test_factory)
    finally:
        if manager is None:
            db.dispose()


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


@pytest.mark.parametrize("mode", ["development", "production"])
def test_chat_route_is_available_without_configured_database(mode):
    model = FakeModelClient()
    with TestClient(app_with_fake(model, mode=mode)) as client:
        assert client.get("/api/v1/health").json() == {"status": "ok"}
        response = send(client, uuid4())
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True)
    assert model.requests == []


@pytest.mark.parametrize("overrides", [
    {"conversation_id": "private-invalid-uuid"}, {"idempotency_key": "private-invalid-key"},
    {"message": 42}, {"message": None}, {"message": " \t\n"}, {"message": "x" * 4001},
    {"message": "private\u0000"}, {"extra": "private"},
])
def test_invalid_chat_is_rejected_before_database_or_model_access(overrides):
    model = FakeModelClient()
    with TestClient(app_with_fake(model)) as client:
        body = dict(conversation_id=str(uuid4()), idempotency_key=str(uuid4()), message="valid")
        response = client.post("/api/v1/chat", json={**body, **overrides})
    assert_chat_error(response, 422, "INVALID_REQUEST")
    assert "private" not in response.text and not model.requests


@pytest.mark.parametrize("field", ["conversation_id", "idempotency_key", "message"])
def test_missing_fields(field):
    body = dict(conversation_id=str(uuid4()), idempotency_key=str(uuid4()), message="hello")
    del body[field]
    with TestClient(app_with_fake(FakeModelClient())) as client:
        assert_chat_error(client.post("/api/v1/chat", json=body), 422, "INVALID_REQUEST")


def test_chat_unknown_conversation_has_no_side_effects(chat_database):
    url, engine, conversation_id = chat_database
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, uuid4())
    assert_chat_error(response, 404, "CONVERSATION_NOT_FOUND")
    assert not model.requests and not chat_rows(engine, conversation_id)


def test_chat_commits_pending_and_processing_before_generation(chat_database):
    url, engine, conversation_id = chat_database
    key = uuid4()
    manager = DatabaseManager(url)
    try:
        def observe():
            assert manager.get_engine().pool.checkedout() == 0
            user, = chat_rows(engine, conversation_id)
            assert user.status == "PROCESSING" and user.generation_attempt_id is not None
        model = FakeModelClient(observe)
        app = app_with_fake(model, url)
        with TestClient(app) as client:
            ack = send(client, conversation_id, " current message ", key)
            assert ack.status_code == 202
            user, = chat_rows(engine, conversation_id)
            assert user.status == "PENDING" and user.generation_attempt_id is None
            assert user.id != key and user.idempotency_key == key and user.generation_sequence == 1
            assert not model.requests
            assert send(client, conversation_id, "current message", key).json() == ack.json()
            assert step(app, url, manager=manager)
            replay = send(client, conversation_id, "current message", key)
            assert replay.status_code == 200
            assert replay.json()["user_message"]["id"] == ack.json()["message_id"]
            assert replay.json()["assistant_message"]["in_reply_to_message_id"] == ack.json()["message_id"]
            assert len(model.requests) == 1
            assert model.requests[0].messages[-1].content == "current message"
            assert len(model.requests[0].messages) == 2
    finally:
        manager.dispose()


@pytest.mark.parametrize("code", list(ModelErrorCode))
def test_terminal_model_errors_preserve_and_fail_the_same_user(chat_database, caplog, code):
    url, engine, conversation_id = chat_database
    key = uuid4()
    def fail():
        raise ModelError(code, "synthetic-private-marker", retryable=code == ModelErrorCode.TIMEOUT)
    model = FakeModelClient(fail)
    app = app_with_fake(model, url)
    with TestClient(app) as client:
        ack = send(client, conversation_id, key=key)
        assert ack.status_code == 202 and step(app, url)
        user, = chat_rows(engine, conversation_id)
        failure = {"code": code.value, "provider_retryable": code == ModelErrorCode.TIMEOUT}
        replay = send(client, conversation_id, key=key)
        assert_chat_error(replay, 409, "SUBMISSION_FAILED", message_id=user.id, status="FAILED",
                          retry_eligible=True, failure=failure)
        history = client.get(f"/api/v1/conversations/{conversation_id}").json()["messages"]
        assert history[0]["failure"] == failure and history[0]["retry_eligible"]
        assert "synthetic-private-marker" not in replay.text + caplog.text
        assert len(model.requests) == 1


def test_queue_capacity_conflict_precedence_and_worker_unavailability(chat_database):
    url, engine, conversation_id = chat_database
    app = app_with_fake(FakeModelClient(), url)
    key = uuid4()
    with TestClient(app) as client:
        first = send(client, conversation_id, key=key)
        for _ in range(4):
            assert send(client, conversation_id).status_code == 202
        assert_chat_error(send(client, conversation_id), 429, "QUEUE_FULL", retryable=True)
        app.state.workers.stop()
        assert send(client, conversation_id, key=key).json() == first.json()
        assert_chat_error(send(client, uuid4(), key=key), 409, "IDEMPOTENCY_CONFLICT")
        assert_chat_error(send(client, conversation_id, message="different", key=key), 409, "IDEMPOTENCY_CONFLICT")
        assert_chat_error(send(client, conversation_id), 503, "WORKERS_UNAVAILABLE", retryable=True)
        no_op = client.post(f"/api/v1/messages/{first.json()['message_id']}/retry")
        assert no_op.status_code == 202 and no_op.json() == first.json()
    with Session(engine) as session:
        assert session.get(Conversation, conversation_id).last_generation_sequence == 5
        assert len(chat_rows(engine, conversation_id)) == 5


def test_claim_failure_skips_generation_and_preserves_pending(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database
    model = FakeModelClient()
    app = app_with_fake(model, url)
    with TestClient(app) as client:
        assert send(client, conversation_id).status_code == 202
        def fail(*args):
            raise OperationalError(None, None, Exception("synthetic-private-marker"))
        monkeypatch.setattr(ChatRepository, "claim", fail)
        with pytest.raises(OperationalError):
            step(app, url)
    user, = chat_rows(engine, conversation_id)
    assert user.status == "PENDING" and not model.requests


def test_assistant_insert_failure_rolls_back_completion(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database
    model = FakeModelClient()
    app = app_with_fake(model, url)
    with TestClient(app) as client:
        assert send(client, conversation_id).status_code == 202
        def fail(*args):
            raise IntegrityError(None, None, Exception("synthetic-private-marker"))
        monkeypatch.setattr(ChatRepository, "add_reply", fail)
        with pytest.raises(IntegrityError):
            step(app, url)
        assert not step(app, url)  # token-bearing owner blocks automatic re-inference
    user, = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING" and len(model.requests) == 1


@pytest.mark.parametrize("retry", [False, True])
def test_commit_uncertainty_is_safe_offline(monkeypatch, retry):
    from app.services.chat import ChatService
    def fail(*args):
        raise CommitUnconfirmed()
    monkeypatch.setattr(ChatService, "retry" if retry else "send", fail)
    with TestClient(app_with_fake(FakeModelClient())) as client:
        response = client.post(f"/api/v1/messages/{uuid4()}/retry") if retry else send(client, uuid4())
    assert_chat_error(response, 503, "SUBMISSION_OUTCOME_UNKNOWN", retryable=not retry)


def test_openapi_async_contract():
    app = app_with_fake(FakeModelClient())
    paths = app.openapi()["paths"]
    assert set(paths["/api/v1/chat"]["post"]["responses"]) == {"202", "200", "404", "409", "422", "429", "500", "503"}
    assert set(paths["/api/v1/messages/{message_id}/retry"]["post"]["responses"]) == {"202", "404", "409", "422", "429", "500", "503"}
