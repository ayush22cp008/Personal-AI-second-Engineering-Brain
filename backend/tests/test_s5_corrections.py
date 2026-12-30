import traceback
from unittest.mock import Mock
from uuid import uuid4

import groq
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import Settings, load_settings
from app.db.models import Message
from app.llm.groq_adapter import GroqModelClient
from app.llm.service import ModelService
from app.llm.types import ModelError, ModelErrorCode, ModelResponse
from app.main import create_app
from app.repositories.chat import ChatRepository
from tests.test_chat import (
    FakeModelClient,
    app_with_fake,
    assert_chat_error,
    chat_database,
    chat_rows,
    send,
)
from tests.test_chat_retry import retry, seed_user
from tests.test_groq_adapter import _http_response, _ok_completion, _request


MARKER = "synthetic-private-marker"


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://{MARKER}:placeholder@localhost/test",
        f"postgresql+asyncpg://{MARKER}@localhost/test",
        f"mysql://{MARKER}@localhost/test",
        "sqlite:///:memory:",
    ],
)
def test_unsupported_database_driver_is_rejected_before_engine_creation(url, monkeypatch, caplog):
    create_engine = Mock(side_effect=AssertionError("Engine initialization must be skipped"))
    monkeypatch.setattr("app.db.session.create_engine", create_engine)
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        assert client.get("/api/v1/health").status_code == 200
        create_engine.assert_not_called()
        listing = client.get("/api/v1/conversations")
        submitted = send(client, uuid4())
    for response in (listing, submitted):
        assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True)
        assert MARKER not in response.text
    create_engine.assert_not_called()
    assert model.requests == []
    assert MARKER not in caplog.text


def test_missing_supported_driver_is_safe_and_lazy(monkeypatch, caplog):
    create_engine = Mock(side_effect=ModuleNotFoundError(MARKER))
    monkeypatch.setattr("app.db.session.create_engine", create_engine)
    model = FakeModelClient()
    with TestClient(app_with_fake(model, "postgresql+psycopg://localhost/test")) as client:
        assert client.get("/api/v1/health").status_code == 200
        create_engine.assert_not_called()
        response = send(client, uuid4())
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True)
    create_engine.assert_called_once()
    assert model.requests == []
    assert MARKER not in response.text and MARKER not in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        {"json": {"message": MARKER + "x" * 4000}},
        {"json": {"message": {"invalid": MARKER}}},
        {"content": '{"message":"' + MARKER, "headers": {"content-type": "application/json"}},
    ],
)
def test_development_validation_does_not_echo_rejected_input(payload, caplog):
    model = FakeModelClient()
    with TestClient(app_with_fake(model, mode="development")) as client:
        response = client.post("/api/v1/dev/model-check", **payload)
    assert_chat_error(response, 422, "INVALID_REQUEST")
    assert model.requests == []
    assert MARKER not in response.text and MARKER not in caplog.text


@pytest.mark.parametrize("field", ["MODEL_TIMEOUT_SECONDS", "MODEL_MAX_RETRIES"])
def test_config_parse_traceback_does_not_echo_invalid_value(field, monkeypatch):
    monkeypatch.setattr("app.config.load_dotenv", lambda: None)
    # Keep a developer override from causing unrelated validation to fail first.
    monkeypatch.delenv("MODEL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv(field, MARKER)
    with pytest.raises(ValueError, match=field) as caught:
        load_settings()
    assert MARKER not in "".join(traceback.format_exception(caught.value))


def test_configurable_model_id_still_accepted(monkeypatch):
    monkeypatch.setattr("app.config.load_dotenv", lambda: None)
    monkeypatch.setenv("GROQ_MODEL", "  synthetic-future-model  ")
    assert load_settings().groq_model == "synthetic-future-model"


def test_groq_constructor_failure_has_safe_configuration_error(monkeypatch, caplog):
    factory = Mock(side_effect=ImportError(MARKER))
    monkeypatch.setattr("app.llm.groq_adapter.groq.Groq", factory)
    with pytest.raises(ModelError) as caught:
        GroqModelClient("synthetic-test-key").generate(_request())
    assert caught.value.code == ModelErrorCode.CONFIGURATION_ERROR
    assert caught.value.status_code == 500 and not caught.value.retryable
    factory.assert_called_once()
    assert "ImportError" in caplog.text
    assert MARKER not in "".join(traceback.format_exception(caught.value))
    assert MARKER not in caplog.text


@pytest.mark.parametrize("phase", ["factory", "sdk", "invocation"])
def test_dev_unexpected_generation_error_preserves_safe_error_shape(phase, monkeypatch, caplog):
    fault = Mock(side_effect=RuntimeError(MARKER))
    settings = Settings(app_name="Test", app_env="development", groq_api_key="synthetic-test-key")
    if phase == "factory":
        monkeypatch.setattr("app.main.GroqModelClient", fault)
        app = create_app(settings)
    elif phase == "sdk":
        monkeypatch.setattr("app.llm.groq_adapter.groq.Groq", fault)
        app = create_app(settings)
    else:
        app = app_with_fake(FakeModelClient(fault), mode="development")

    with TestClient(app) as client:
        response = client.post("/api/v1/dev/model-check", json={"message": MARKER})

    expected_code = "PROVIDER_ERROR" if phase == "invocation" else "CONFIGURATION_ERROR"
    assert response.status_code == (502 if phase == "invocation" else 500)
    assert set(response.json()) == {"detail"}
    detail = response.json()["detail"]
    assert set(detail) == {"error_code", "message", "retryable"}
    assert detail["error_code"] == expected_code and detail["retryable"] is False
    fault.assert_called_once()
    assert "RuntimeError" in caplog.text
    assert MARKER not in response.text and MARKER not in caplog.text


@pytest.mark.parametrize("operation", ["send", "retry"])
@pytest.mark.parametrize("phase", ["factory", "sdk", "invocation"])
def test_persistent_unexpected_failure_fails_only_the_owned_user(
    chat_database, operation, phase, monkeypatch, caplog
):
    url, engine, conversation_id = chat_database
    prior_id = None
    if operation == "retry":
        prior_id, _ = seed_user(engine, conversation_id, "FAILED")

    observed = []

    def fail(*args, **kwargs):
        user, = chat_rows(engine, conversation_id)
        assert user.status == "PROCESSING"
        observed.append(user.id)
        raise RuntimeError(MARKER)

    settings = Settings(app_name="Test", app_env="production", groq_api_key="synthetic-test-key", database_url=url)
    if phase == "factory":
        monkeypatch.setattr("app.main.GroqModelClient", fail)
        app = create_app(settings)
    elif phase == "sdk":
        monkeypatch.setattr("app.llm.groq_adapter.groq.Groq", fail)
        app = create_app(settings)
    else:
        app = app_with_fake(FakeModelClient(fail), url)

    with TestClient(app) as client:
        response = send(client, conversation_id, MARKER) if prior_id is None else retry(client, prior_id)

    user, = chat_rows(engine, conversation_id)
    assert user.status == "FAILED" and user.role == "user"
    assert observed == [user.id]
    assert prior_id is None or prior_id == user.id
    if phase == "invocation":
        assert_chat_error(response, 502, "PROVIDER_ERROR", message_id=user.id, status="FAILED")
    else:
        assert_chat_error(response, 500, "CONFIGURATION_ERROR", message_id=user.id, status="FAILED")
    assert "RuntimeError" in caplog.text
    assert MARKER not in response.text and MARKER not in caplog.text


def test_unexpected_model_failure_cannot_overwrite_replaced_attempt(chat_database):
    url, engine, conversation_id = chat_database
    new_attempt = uuid4()

    def replace_attempt_and_fail():
        with Session(engine) as session, session.begin():
            session.execute(update(Message).where(Message.conversation_id == conversation_id)
                            .values(generation_attempt_id=new_attempt))
        raise RuntimeError(MARKER)

    with TestClient(app_with_fake(FakeModelClient(replace_attempt_and_fail), url)) as client:
        response = send(client, conversation_id)
    user, = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING" and user.generation_attempt_id == new_attempt
    assert_chat_error(response, 409, "MESSAGE_STATE_CONFLICT", message_id=user.id, status="PROCESSING")
    assert MARKER not in response.text


def test_unexpected_model_failure_does_not_hide_failed_state_persistence_error(chat_database, monkeypatch):
    url, engine, conversation_id = chat_database

    def fail():
        raise RuntimeError(MARKER)

    transition = Mock(side_effect=OperationalError(None, None, Exception(MARKER)))
    monkeypatch.setattr(ChatRepository, "finish_attempt", transition)
    with TestClient(app_with_fake(FakeModelClient(fail), url)) as client:
        response = send(client, conversation_id)
    user, = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING"
    transition.assert_called_once()
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True, message_id=user.id)
    assert MARKER not in response.text


@pytest.mark.parametrize(
    "upstream_status, error_type, public_status, code",
    [
        (429, groq.RateLimitError, 429, "RATE_LIMITED"),
        (502, groq.InternalServerError, 503, "TRANSIENT_FAILURE"),
    ],
)
def test_long_retry_after_allows_manual_retry_but_stops_adapter_retries(
    chat_database, upstream_status, error_type, public_status, code
):
    url, engine, conversation_id = chat_database
    sdk = Mock()
    sdk.chat.completions.create.side_effect = error_type(
        MARKER, response=_http_response(upstream_status, {"Retry-After": "45"}), body={"message": MARKER}
    )
    sleep = Mock()
    settings = Settings(app_name="Test", app_env="development", groq_api_key="", database_url=url)
    service = ModelService(GroqModelClient("", client=sdk, sleep_fn=sleep), settings)
    with TestClient(create_app(settings, service)) as client:
        failed = send(client, conversation_id)
        user, = chat_rows(engine, conversation_id)
        assert user.status == "FAILED"
        assert_chat_error(failed, public_status, code, retryable=True, message_id=user.id, status="FAILED")
        sdk.chat.completions.create.assert_called_once()
        dev = client.post("/api/v1/dev/model-check", json={"message": "synthetic input"})
        assert dev.status_code == upstream_status
        assert dev.json()["detail"]["error_code"] == code
        assert dev.json()["detail"]["retryable"] is False
        assert sdk.chat.completions.create.call_count == 2
        sleep.assert_not_called()
    assert MARKER not in failed.text and MARKER not in dev.text


def test_valid_late_model_reply_persists_under_owning_attempt(chat_database):
    url, engine, conversation_id = chat_database
    clock = [0.0]

    def complete_late(**kwargs):
        assert kwargs["timeout"] == 30.0
        clock[0] += 121.0
        return _ok_completion("valid late reply")

    sdk = Mock()
    sdk.chat.completions.create.side_effect = complete_late
    settings = Settings(
        app_name="Test", app_env="production", groq_api_key="", database_url=url,
        model_max_total_duration_seconds=120.0,
    )
    service = ModelService(GroqModelClient("", client=sdk, monotonic_fn=lambda: clock[0]), settings)
    with TestClient(create_app(settings, service)) as client:
        response = send(client, conversation_id)
    assert response.status_code == 200 and clock[0] == 121.0
    sdk.chat.completions.create.assert_called_once()
    assert {row.role: row.status for row in chat_rows(engine, conversation_id)} == {
        "user": "COMPLETED", "assistant": "COMPLETED",
    }
    assert response.json()["assistant_message"]["content"] == "valid late reply"


def test_nul_in_chat_input_is_rejected_before_persisting_or_generating(chat_database):
    url, engine, conversation_id = chat_database
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id, MARKER + "\x00")
    assert_chat_error(response, 422, "INVALID_REQUEST")
    assert MARKER not in response.text
    assert not chat_rows(engine, conversation_id) and not model.requests


def test_nul_in_model_output_fails_user_without_assistant_insert(chat_database, monkeypatch, caplog):
    url, engine, conversation_id = chat_database
    model = Mock()
    model.generate.return_value = ModelResponse(content=MARKER + "\x00", model="synthetic")
    add_reply = Mock(side_effect=AssertionError("Assistant insert must be skipped"))
    monkeypatch.setattr(ChatRepository, "add_reply", add_reply)
    with TestClient(app_with_fake(model, url)) as client:
        response = send(client, conversation_id)
    user, = chat_rows(engine, conversation_id)
    assert user.role == "user" and user.status == "FAILED"
    assert_chat_error(response, 502, "PROVIDER_ERROR", message_id=user.id, status="FAILED")
    add_reply.assert_not_called()
    model.generate.assert_called_once()
    assert MARKER not in response.text and MARKER not in caplog.text


def test_conversation_offset_accepts_postgres_bigint_max_and_rejects_next_value(chat_database):
    url, _, _ = chat_database
    with TestClient(app_with_fake(FakeModelClient(), url)) as client:
        path = "/api/v1/conversations"
        largest_offset = 2**63 - 1
        valid = client.get(path, params={"offset": largest_offset})
        invalid = client.get(path, params={"offset": largest_offset + 1})
    assert valid.status_code == 200
    assert valid.json() == {"items": [], "limit": 20, "offset": largest_offset}
    assert_chat_error(invalid, 422, "INVALID_REQUEST")


def test_completion_commit_failure_rolls_back_user_and_reply(chat_database, caplog):
    url, engine, conversation_id = chat_database
    staged = {}

    def fail_commit(connection):
        staged.update(connection.execute(
            select(Message.role, Message.status).where(Message.conversation_id == conversation_id)
        ).all())
        raise OperationalError(None, None, Exception(MARKER))

    def observe_generation():
        event.listen(app.state.database.get_engine(), "commit", fail_commit, once=True)

    model = FakeModelClient(observe_generation)
    app = app_with_fake(model, url)
    with TestClient(app) as client:
        response = send(client, conversation_id)

    assert staged == {"user": "COMPLETED", "assistant": "COMPLETED"}
    user, = chat_rows(engine, conversation_id)
    assert user.status == "PROCESSING" and user.generation_attempt_id is not None
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True, message_id=user.id)
    assert MARKER not in response.text and MARKER not in caplog.text
