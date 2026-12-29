from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.db.models import Conversation, Message
from app.llm.types import ModelError, ModelErrorCode
from app.repositories.chat import ChatRepository
from tests.test_chat import FakeModelClient, app_with_fake, assert_chat_error, chat_rows, send


WAIT_SECONDS = 10
STATES = [("FAILED", 0), ("PENDING", 32), ("PROCESSING", 152)]


def retry(client, message_id):
    return client.post(f"/api/v1/messages/{message_id}/retry")


@pytest.fixture
def retry_database(isolated_database):
    url, engine, owned_ids = isolated_database
    conversation_id = uuid4()
    owned_ids.append(conversation_id)
    with Session(engine) as session, session.begin():
        session.add(Conversation(id=conversation_id))
    return url, engine, conversation_id


def seed_user(engine, conversation_id, status, age=0, *, missing_start=False):
    message_id = uuid4()
    previous_attempt = uuid4() if status != "PENDING" else None
    with Session(engine) as session, session.begin():
        now = session.scalar(select(func.clock_timestamp()))
        started = None if missing_start or status == "PENDING" else now - timedelta(seconds=age)
        session.add(Message(
            id=message_id,
            conversation_id=conversation_id,
            role="user",
            status=status,
            content="stored user text",
            created_at=now - timedelta(seconds=age),
            generation_attempt_id=previous_attempt,
            processing_started_at=started,
        ))
    return message_id, previous_attempt


def set_message_age(engine, message_id, column, seconds):
    with Session(engine) as session, session.begin():
        session.execute(
            update(Message).where(Message.id == message_id).values(
                {column: func.clock_timestamp() - timedelta(seconds=seconds)}
            )
        )


def assert_completed_pair(engine, conversation_id, message_id):
    rows = chat_rows(engine, conversation_id)
    user, = [row for row in rows if row.role == "user"]
    reply, = [row for row in rows if row.role == "assistant"]
    assert user.id == reply.in_reply_to_message_id == message_id
    assert user.status == reply.status == "COMPLETED"
    return user, reply


@pytest.mark.parametrize("env", ["development", "production"])
def test_retry_route_validates_uuid_and_is_safe_without_database(env):
    model = FakeModelClient()
    with TestClient(app_with_fake(model, mode=env)) as client:
        invalid = retry(client, "private-invalid-uuid")
        assert_chat_error(invalid, 422, "INVALID_REQUEST")
        assert "private" not in invalid.text
        assert_chat_error(retry(client, uuid4()), 503, "DATABASE_UNAVAILABLE", retryable=True)
    assert model.requests == []


def test_retry_missing_message_does_not_generate(retry_database):
    url, engine, conversation_id = retry_database
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        assert_chat_error(retry(client, uuid4()), 404, "MESSAGE_NOT_FOUND")
    assert chat_rows(engine, conversation_id) == []
    assert model.requests == []


def test_retry_rejects_ineligible_existing_messages(retry_database):
    url, engine, conversation_id = retry_database
    completed, _ = seed_user(engine, conversation_id, "COMPLETED")
    fresh, _ = seed_user(engine, conversation_id, "PENDING", 28)
    active, _ = seed_user(engine, conversation_id, "PROCESSING", 148)
    missing_timestamp, _ = seed_user(engine, conversation_id, "PROCESSING", 200, missing_start=True)
    invalid_timestamp, _ = seed_user(engine, conversation_id, "PROCESSING", 200)
    assistant = uuid4()
    with Session(engine) as session, session.begin():
        session.execute(
            update(Message).where(Message.id == invalid_timestamp)
            .values(processing_started_at=text("'-infinity'::timestamptz"))
        )
        session.add(Message(
            id=assistant, conversation_id=conversation_id, role="assistant", status="COMPLETED",
            content="stored assistant text", in_reply_to_message_id=completed,
        ))
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        for message_id, status in [
            (fresh, "PENDING"), (active, "PROCESSING"), (missing_timestamp, "PROCESSING"),
            (invalid_timestamp, "PROCESSING"), (completed, "COMPLETED"), (assistant, "COMPLETED"),
        ]:
            assert_chat_error(
                retry(client, message_id), 409, "MESSAGE_STATE_CONFLICT",
                message_id=message_id, status=status,
            )
    assert model.requests == []


@pytest.mark.parametrize("state, age", STATES)
def test_retry_commits_claim_and_generates_only_from_stored_message(retry_database, state, age):
    url, engine, conversation_id = retry_database
    message_id, previous_attempt = seed_user(engine, conversation_id, state, age)
    with Session(engine) as session, session.begin():
        parent = session.get(Conversation, conversation_id)
        parent.updated_at -= timedelta(minutes=5)
        old_updated_at = parent.updated_at
        previous = session.get(Message, message_id)
        created_at, old_start = previous.created_at, previous.processing_started_at
        earlier_id = uuid4()
        session.add(Message(
            id=earlier_id, conversation_id=conversation_id, role="user", status="COMPLETED", content="earlier history",
        ))

    observed = {}

    def observe_committed_claim():
        assert app.state.database.get_engine().pool.checkedout() == 0
        with Session(engine) as independent:
            claimed = independent.get(Message, message_id)
            assert claimed.status == "PROCESSING"
            assert claimed.generation_attempt_id is not None
            assert claimed.generation_attempt_id != previous_attempt
            assert claimed.processing_started_at is not None
            assert old_start is None or claimed.processing_started_at > old_start
            assert claimed.created_at == created_at
            observed["token"] = claimed.generation_attempt_id
            observed["started_at"] = claimed.processing_started_at
            observed["updated_at"] = independent.get(Conversation, conversation_id).updated_at
            assert observed["updated_at"] > old_updated_at

    model = FakeModelClient(observe_committed_claim)
    app = app_with_fake(model, url)
    with TestClient(app) as client:
        response = client.post(f"/api/v1/messages/{message_id}/retry", json={"message": "replacement text"})
        assert response.status_code == 200
        history = client.get(f"/api/v1/conversations/{conversation_id}").json()
        listing = client.get("/api/v1/conversations").json()["items"]

    assert len(model.requests) == 1
    assert [(item.role, item.content) for item in model.requests[0].messages if item.role != "system"] == [
        ("user", "stored user text"),
    ]
    pair = response.json()
    assert set(pair) == {"user_message", "assistant_message"}
    assert set(pair["user_message"]) == {"id", "role", "status", "content", "created_at"}
    assert set(pair["assistant_message"]) == set(pair["user_message"]) | {"in_reply_to_message_id"}
    user, reply = pair["user_message"], pair["assistant_message"]
    assert user["id"] == reply["in_reply_to_message_id"] == str(message_id)
    assert user["content"] == "stored user text"
    assert user["role"] == "user" and reply["role"] == "assistant"
    assert user["status"] == reply["status"] == "COMPLETED"
    assert datetime.fromisoformat(user["created_at"]) == created_at
    assert datetime.fromisoformat(reply["created_at"]).tzinfo == timezone.utc
    assert datetime.fromisoformat(history["updated_at"]) > observed["updated_at"]
    assert {item["id"] for item in history["messages"]} == {str(earlier_id), user["id"], reply["id"]}
    assert listing[0]["message_count"] == 3
    rows = chat_rows(engine, conversation_id)
    original = next(row for row in rows if row.id == message_id)
    assert original.generation_attempt_id == observed["token"]
    assert original.processing_started_at == observed["started_at"]
    assert len(rows) == 3


def test_failed_retry_commits_failed_and_preserves_user(retry_database, caplog):
    url, engine, conversation_id = retry_database
    message_id, previous_attempt = seed_user(engine, conversation_id, "FAILED")

    def fail():
        user, = chat_rows(engine, conversation_id)
        assert user.status == "PROCESSING" and user.generation_attempt_id != previous_attempt
        raise ModelError(ModelErrorCode.RATE_LIMITED, "private provider detail", retryable=True)

    model = FakeModelClient(fail)
    with TestClient(app_with_fake(model, url)) as client:
        response = retry(client, message_id)
    assert_chat_error(response, 429, "RATE_LIMITED", retryable=True, message_id=message_id, status="FAILED")
    user, = chat_rows(engine, conversation_id)
    assert user.id == message_id and user.status == "FAILED" and user.content == "stored user text"
    assert len(model.requests) == 1 and "private" not in response.text and "private" not in caplog.text


def test_recovers_pending_after_initial_claim_database_failure(retry_database, monkeypatch):
    url, engine, conversation_id = retry_database

    def fail_claim(*args):
        raise OperationalError(None, None, Exception("private SQL failure"))

    monkeypatch.setattr(ChatRepository, "claim_pending", fail_claim)
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        failed = send(client, conversation_id)
        user, = chat_rows(engine, conversation_id)
        message_id = user.id
        assert_chat_error(failed, 503, "DATABASE_UNAVAILABLE", retryable=True, message_id=message_id)
        assert user.status == "PENDING" and model.requests == []
        assert_chat_error(retry(client, message_id), 409, "MESSAGE_STATE_CONFLICT", message_id=message_id, status="PENDING")
        set_message_age(engine, message_id, Message.created_at, 32)
        assert retry(client, message_id).status_code == 200
    assert_completed_pair(engine, conversation_id, message_id)
    assert len(model.requests) == 1


def test_recovery_and_delayed_initial_claim_cannot_both_generate(retry_database, monkeypatch):
    url, engine, conversation_id = retry_database
    before_initial_claim, resume_initial = Event(), Event()
    claim = ChatRepository.claim_pending

    def delayed_claim(repository, message_id, attempt_id):
        before_initial_claim.set()
        assert resume_initial.wait(WAIT_SECONDS)
        return claim(repository, message_id, attempt_id)

    monkeypatch.setattr(ChatRepository, "claim_pending", delayed_claim)
    initial_model, recovery_model = FakeModelClient(), FakeModelClient()
    with (
        TestClient(app_with_fake(initial_model, url)) as initial_client,
        TestClient(app_with_fake(recovery_model, url)) as recovery_client,
        ThreadPoolExecutor(max_workers=1) as workers,
    ):
        initial = workers.submit(send, initial_client, conversation_id)
        try:
            assert before_initial_claim.wait(WAIT_SECONDS)
            user, = chat_rows(engine, conversation_id)
            assert user.status == "PENDING"
            set_message_age(engine, user.id, Message.created_at, 32)
            assert retry(recovery_client, user.id).status_code == 200
        finally:
            resume_initial.set()
        assert_chat_error(
            initial.result(WAIT_SECONDS), 409, "MESSAGE_STATE_CONFLICT", message_id=user.id, status="COMPLETED"
        )
    assert initial_model.requests == [] and len(recovery_model.requests) == 1
    assert_completed_pair(engine, conversation_id, user.id)


def assert_postgres_blocking(engine, blocked_pid, owner_pid):
    deadline = monotonic() + WAIT_SECONDS
    with engine.connect() as observer:
        while monotonic() < deadline:
            blockers = observer.scalar(text("SELECT pg_blocking_pids(:pid)"), {"pid": blocked_pid})
            if owner_pid in blockers:
                return
            sleep(0.01)
    pytest.fail("Second retry never waited on the first PostgreSQL transaction")


@pytest.mark.parametrize("state, age", STATES)
def test_concurrent_retries_have_one_postgres_claim_winner(retry_database, monkeypatch, state, age):
    url, engine, conversation_id = retry_database
    message_id, _ = seed_user(engine, conversation_id, state, age)
    first_has_row, second_entering, release_claim, release_model = [Event() for _ in range(4)]
    pids = {}
    claim = ChatRepository.claim_retry

    def overlapping_claim(repository, requested_id, attempt_id):
        repository.session.execute(text("SET LOCAL lock_timeout = '12s'"))
        pid = repository.session.scalar(select(func.pg_backend_pid()))
        if not first_has_row.is_set():
            claimed = claim(repository, requested_id, attempt_id)
            assert claimed is not None
            pids["owner"] = pid
            first_has_row.set()
            assert release_claim.wait(WAIT_SECONDS)
            return claimed
        pids["blocked"] = pid
        second_entering.set()
        return claim(repository, requested_id, attempt_id)

    def generate():
        assert release_model.wait(WAIT_SECONDS)

    monkeypatch.setattr(ChatRepository, "claim_retry", overlapping_claim)
    winner, loser = FakeModelClient(generate), FakeModelClient()
    with (
        TestClient(app_with_fake(winner, url)) as first,
        TestClient(app_with_fake(loser, url)) as second,
        ThreadPoolExecutor(max_workers=2) as workers,
    ):
        first_result = workers.submit(retry, first, message_id)
        try:
            assert first_has_row.wait(WAIT_SECONDS)
            second_result = workers.submit(retry, second, message_id)
            assert second_entering.wait(WAIT_SECONDS)
            assert pids["owner"] != pids["blocked"]
            assert_postgres_blocking(engine, pids["blocked"], pids["owner"])
            release_claim.set()
            assert_chat_error(
                second_result.result(WAIT_SECONDS), 409, "MESSAGE_STATE_CONFLICT",
                message_id=message_id, status="PROCESSING",
            )
        finally:
            release_claim.set()
            release_model.set()
        assert first_result.result(WAIT_SECONDS).status_code == 200
    assert len(winner.requests) == 1 and loser.requests == []
    assert_completed_pair(engine, conversation_id, message_id)


@pytest.mark.parametrize("old_model_fails", [False, True])
def test_lease_takeover_fences_old_worker(retry_database, old_model_fails):
    url, engine, conversation_id = retry_database
    old_running, resume_old, new_running, resume_new = [Event() for _ in range(4)]

    def old_generation():
        old_running.set()
        assert resume_old.wait(WAIT_SECONDS)
        if old_model_fails:
            raise ModelError(ModelErrorCode.TIMEOUT, "private old failure")

    def new_generation():
        new_running.set()
        assert resume_new.wait(WAIT_SECONDS)

    old, new = FakeModelClient(old_generation), FakeModelClient(new_generation)
    with (
        TestClient(app_with_fake(old, url)) as old_client,
        TestClient(app_with_fake(new, url)) as new_client,
        ThreadPoolExecutor(max_workers=2) as workers,
    ):
        initial = workers.submit(send, old_client, conversation_id)
        try:
            assert old_running.wait(WAIT_SECONDS)
            old_row, = chat_rows(engine, conversation_id)
            assert old_row.status == "PROCESSING"
            set_message_age(engine, old_row.id, Message.processing_started_at, 152)
            takeover = workers.submit(retry, new_client, old_row.id)
            assert new_running.wait(WAIT_SECONDS)
            new_row, = chat_rows(engine, conversation_id)
            assert new_row.id == old_row.id and new_row.status == "PROCESSING"
            assert old_row.generation_attempt_id != new_row.generation_attempt_id
            resume_old.set()
            assert_chat_error(
                initial.result(WAIT_SECONDS), 409, "MESSAGE_STATE_CONFLICT",
                message_id=new_row.id, status="PROCESSING",
            )
            still_owned, = chat_rows(engine, conversation_id)
            assert still_owned.status == "PROCESSING"
            assert still_owned.generation_attempt_id == new_row.generation_attempt_id
        finally:
            resume_old.set()
            resume_new.set()
        assert takeover.result(WAIT_SECONDS).status_code == 200
    assert len(old.requests) == len(new.requests) == 1
    finished, _ = assert_completed_pair(engine, conversation_id, old_row.id)
    assert finished.generation_attempt_id == new_row.generation_attempt_id


def test_retry_claim_database_failure_does_not_generate(retry_database, monkeypatch):
    url, engine, conversation_id = retry_database
    message_id, attempt = seed_user(engine, conversation_id, "FAILED")

    def unavailable(*args):
        raise OperationalError(None, None, Exception("private SQL failure"))

    monkeypatch.setattr(ChatRepository, "claim_retry", unavailable)
    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        response = retry(client, message_id)
    assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True)
    assert "private" not in response.text and model.requests == []
    row, = chat_rows(engine, conversation_id)
    assert row.status == "FAILED" and row.generation_attempt_id == attempt


def test_retry_insert_failure_rolls_back_and_same_user_can_recover(retry_database, monkeypatch):
    url, engine, conversation_id = retry_database
    message_id, _ = seed_user(engine, conversation_id, "FAILED")
    add_reply = ChatRepository.add_reply

    def insert_invalid_reply(repository, user, content):
        assert user.status == "COMPLETED"
        return add_reply(repository, user, None)

    model = FakeModelClient()
    with TestClient(app_with_fake(model, url)) as client:
        with monkeypatch.context() as patch:
            patch.setattr(ChatRepository, "add_reply", insert_invalid_reply)
            response = retry(client, message_id)
        assert_chat_error(response, 500, "DATABASE_ERROR", message_id=message_id)
        pending_recovery, = chat_rows(engine, conversation_id)
        assert pending_recovery.status == "PROCESSING"
        assert_chat_error(
            retry(client, message_id), 409, "MESSAGE_STATE_CONFLICT", message_id=message_id, status="PROCESSING",
        )
        set_message_age(engine, message_id, Message.processing_started_at, 152)
        assert retry(client, message_id).status_code == 200

    completed, _ = assert_completed_pair(engine, conversation_id, message_id)
    assert completed.generation_attempt_id != pending_recovery.generation_attempt_id
    assert len(model.requests) == 2
    with pytest.raises(IntegrityError) as error, Session(engine) as session, session.begin():
        session.add(Message(
            conversation_id=conversation_id, role="assistant", status="COMPLETED",
            content="duplicate", in_reply_to_message_id=message_id,
        ))
        session.flush()
    assert error.value.orig.diag.constraint_name == "uq_messages_assistant_in_reply_to"
    assert_completed_pair(engine, conversation_id, message_id)
