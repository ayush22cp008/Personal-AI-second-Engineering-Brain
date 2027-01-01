from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from uuid import UUID, uuid4

import pytest
from tests.local_client import LocalTestClient as TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.db.models import Conversation, Message
from app.db.session import DatabaseManager
from app.llm.types import ModelError, ModelErrorCode
from app.repositories.chat import ChatRepository
from app.services.chat import ChatService
from app.services.generation_queue import GenerationQueue
from tests.test_chat import FakeModelClient, app_with_fake, assert_chat_error, chat_database, chat_rows, send, step


def retry(client, message_id):
    return client.post(f"/api/v1/messages/{message_id}/retry")


def age(engine, message_id, seconds):
    with Session(engine) as session, session.begin():
        session.execute(update(Message).where(Message.id == message_id)
                        .values(processing_started_at=func.clock_timestamp() - timedelta(seconds=seconds)))


def add_conversation(engine, owned_ids):
    with Session(engine) as session, session.begin():
        conversation = Conversation()
        session.add(conversation)
        session.flush()
        owned_ids.append(conversation.id)
        return conversation.id


def claim(queue):
    result = queue.claim(lambda: False)
    assert result is not None
    return result


@pytest.mark.parametrize("mode", ["development", "production"])
def test_retry_route_validates_uuid_and_is_safe_without_database(mode):
    with TestClient(app_with_fake(FakeModelClient(), mode=mode)) as client:
        assert_chat_error(retry(client, "private-uuid"), 422, "INVALID_REQUEST")
        assert_chat_error(retry(client, uuid4()), 503, "DATABASE_UNAVAILABLE", retryable=True)


def test_retry_missing_and_pending_noop(chat_database):
    url, engine, cid = chat_database
    app = app_with_fake(FakeModelClient(), url)
    with TestClient(app) as client:
        assert_chat_error(retry(client, uuid4()), 404, "MESSAGE_NOT_FOUND")
        ack = send(client, cid)
        assert retry(client, ack.json()["message_id"]).json() == ack.json()
        assert len(chat_rows(engine, cid)) == 1
        with Session(engine) as session:
            assert session.get(Conversation, cid).last_generation_sequence == 1


def test_fifo_failed_tail_and_retry_conflicts(chat_database):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    q = GenerationQueue(db)
    app = app_with_fake(FakeModelClient(), url)
    try:
        with TestClient(app) as client:
            a, b = [send(client, cid, s).json() for s in ("a", "b")]
            first = claim(q)
            assert str(first.message_id) == a["message_id"]
            assert q.claim(lambda: False) is None
            assert_chat_error(retry(client, first.message_id), 409, "MESSAGE_STATE_CONFLICT",
                              message_id=first.message_id, status="PROCESSING", retry_eligible=False)
            assert q.finish(first, failure=ModelError(ModelErrorCode.TIMEOUT, "private", retryable=True))
            r = retry(client, first.message_id)
            assert r.status_code == 202 and r.json()["message_id"] == a["message_id"]
            assert r.json()["idempotency_key"] == a["idempotency_key"] and r.json()["created_at"] == a["created_at"]
            second = claim(q)
            assert str(second.message_id) == b["message_id"]
            assert q.finish(second, content="second reply")
            again = claim(q)
            assert again.message_id == first.message_id and again.attempt_id != first.attempt_id
            assert q.finish(again, content="first reply")
            assert q.claim(lambda: False) is None
            assert_chat_error(retry(client, again.message_id), 409, "MESSAGE_STATE_CONFLICT",
                              message_id=again.message_id, status="COMPLETED", retry_eligible=False)
            rows = chat_rows(engine, cid)
            assistant = next(row for row in rows if row.role == "assistant")
            assert_chat_error(retry(client, assistant.id), 409, "MESSAGE_STATE_CONFLICT",
                              message_id=assistant.id, status="COMPLETED", retry_eligible=False)
            assert len(rows) == 4
            assert next(r for r in rows if r.id == again.message_id).generation_sequence == 3
    finally:
        db.dispose()


@pytest.mark.parametrize("old_failure", [False, True])
def test_stale_reservation_at_full_queue_fences_immediately_and_after_new_claim(chat_database, old_failure):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    q = GenerationQueue(db)
    app = app_with_fake(FakeModelClient(), url)
    try:
        with TestClient(app) as client:
            first = send(client, cid).json()
            old = claim(q)
            for _ in range(5):
                assert send(client, cid).status_code == 202
            assert_chat_error(send(client, cid), 429, "QUEUE_FULL", retryable=True)
            age(engine, old.message_id, 150)
            assert q.claim(lambda: False) is None  # expired token owner is never auto-claimed
            # Absent workers: no mutation; reservation succeeds even at full capacity once available.
            app.state.workers.stop()
            assert_chat_error(retry(client, old.message_id), 503, "WORKERS_UNAVAILABLE", retryable=True)
            app.state.workers.start()
            reserved = retry(client, old.message_id)
            assert reserved.status_code == 202 and reserved.json()["work_state"] == "RECOVERY_QUEUED"
            assert retry(client, old.message_id).json() == reserved.json()
            assert reserved.json()["message_id"] == first["message_id"]
            stale = {"failure": ModelError(ModelErrorCode.PROVIDER_ERROR, "private")} if old_failure else {"content": "obsolete"}
            assert not q.finish(old, **stale)
            # Simulated worker restart: new independent manager claims reserved head.
            db.dispose()
            new = claim(q)
            assert new.message_id == old.message_id and new.attempt_id != old.attempt_id
            assert not q.finish(old, **stale)
            assert_chat_error(retry(client, new.message_id), 409, "MESSAGE_STATE_CONFLICT",
                              message_id=new.message_id, status="PROCESSING", retry_eligible=False)
            assert q.finish(new, content="owned")
            following = claim(q)
            assert following.message_id != new.message_id and not q.finish(old, **stale)
            assert q.finish(following, content="next")
            rows = chat_rows(engine, cid)
            first_row = next(r for r in rows if r.id == old.message_id)
            assert first_row.generation_sequence == 1
            assert len([r for r in rows if r.in_reply_to_message_id == old.message_id]) == 1
    finally:
        db.dispose()


def test_valid_late_owner_without_supersession(chat_database):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    try:
        with TestClient(app_with_fake(FakeModelClient(), url)) as client:
            assert send(client, cid).status_code == 202
            q = GenerationQueue(db)
            current = claim(q)
            age(engine, current.message_id, 151)
            assert q.finish(current, content="late owned reply")
            assert len(chat_rows(engine, cid)) == 2
    finally:
        db.dispose()


def test_failed_retry_full_keeps_metadata_and_counter(chat_database):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    try:
        app = app_with_fake(FakeModelClient(), url)
        with TestClient(app) as client:
            assert send(client, cid).status_code == 202
            q = GenerationQueue(db)
            first = claim(q)
            assert q.finish(first, failure=ModelError(ModelErrorCode.RATE_LIMITED, "private"))
            for _ in range(5):
                assert send(client, cid).status_code == 202
            assert_chat_error(retry(client, first.message_id), 429, "QUEUE_FULL", retryable=True,
                              message_id=first.message_id, status="FAILED", retry_eligible=True,
                              failure={"code":"RATE_LIMITED", "provider_retryable":False})
            with Session(engine) as session:
                user = session.get(Message, first.message_id)
                assert user.status == "FAILED" and user.generation_sequence == 1
                assert session.get(Conversation, cid).last_generation_sequence == 6
    finally:
        db.dispose()


def assert_postgres_blocking(engine, blocked_pid, owner_pid):
    deadline = monotonic() + 0.75
    while monotonic() < deadline:
        with engine.connect() as connection:
            if owner_pid in connection.scalar(text("select pg_blocking_pids(:pid)"), {"pid": blocked_pid}):
                return
        sleep(0.01)
    pytest.fail("Expected independent PostgreSQL session blocking was not observed")


@pytest.mark.parametrize("conflict", [False, True])
def test_concurrent_key_deliveries_independent_sessions(isolated_database, monkeypatch, conflict):
    url, engine, owned_ids = isolated_database
    first_cid = add_conversation(engine, owned_ids)
    second_cid = add_conversation(engine, owned_ids) if conflict else first_cid
    key = uuid4()
    a, b = DatabaseManager(url), DatabaseManager(url)
    first_locked, second_entered, release = Event(), Event(), Event()
    pids = {}
    original = ChatRepository.lock_key
    def controlled(repo, requested_key):
        pid = repo.session.scalar(select(func.pg_backend_pid()))
        if not first_locked.is_set():
            original(repo, requested_key)
            pids["first"] = pid
            first_locked.set()
            assert release.wait(2)
        else:
            pids["second"] = pid
            second_entered.set()
            original(repo, requested_key)
    monkeypatch.setattr(ChatRepository, "lock_key", controlled)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(ChatService(a, lambda: True).send, first_cid, "same", key)
            try:
                assert first_locked.wait(2)
                f2 = pool.submit(ChatService(b, lambda: True).send, second_cid, "same", key)
                assert second_entered.wait(2)
                assert pids["first"] != pids["second"]
                assert_postgres_blocking(engine, pids["second"], pids["first"])
            finally:
                release.set()
            result = f1.result(timeout=3)
            if conflict:
                from app.services.chat import ChatFault
                with pytest.raises(ChatFault) as caught:
                    f2.result(timeout=3)
                assert caught.value.error.error_code == "IDEMPOTENCY_CONFLICT"
                assert caught.value.error.message_id is None
                assert not chat_rows(engine, second_cid)
            else:
                assert f2.result(timeout=3).message_id == result.message_id
            assert len(chat_rows(engine, first_cid)) == 1
    finally:
        release.set()
        a.dispose()
        b.dispose()


def test_two_orphans_block_only_own_conversations_and_skip_locked(isolated_database):
    url, engine, owned_ids = isolated_database
    ids = [add_conversation(engine, owned_ids) for _ in range(4)]
    db = DatabaseManager(url)
    svc = ChatService(db, lambda: True)
    q = GenerationQueue(db)
    try:
        for cid in ids:
            svc.send(cid, "synthetic", uuid4())
        a, b = claim(q), claim(q)
        assert a.conversation_id == ids[0] and b.conversation_id == ids[1]
        # Two fresh recorded owners do not impose a process-wide age-based budget.
        with Session(engine) as holder, holder.begin():
            holder.scalar(select(Conversation).where(Conversation.id == ids[2]).with_for_update())
            c = claim(q)
            assert c.conversation_id == ids[3]
        d = claim(q)
        assert d.conversation_id == ids[2]
        assert q.finish(c, content="done") and q.finish(d, content="done")
    finally:
        db.dispose()


def test_real_workers_two_slots_automatic_next_and_restart(isolated_database):
    url, engine, owned_ids = isolated_database
    ids = [add_conversation(engine, owned_ids) for _ in range(3)]
    release, both_entered = Event(), Event()
    import threading
    lock = threading.Lock()
    started = []
    def generate():
        with lock:
            started.append(threading.current_thread().name)
            if len(started) == 2:
                both_entered.set()
        assert release.wait(5)
    # Persist work and exit the first app before any generation; next lifespan resumes it.
    with TestClient(app_with_fake(FakeModelClient(), url)) as client:
        for cid in ids:
            assert send(client, cid).status_code == 202
        assert send(client, ids[0], "next same conversation").status_code == 202
    model = FakeModelClient(generate)
    app = app_with_fake(model, url, real_workers=True)
    owned_ids.worker_cohorts.append(app.state.workers)
    with TestClient(app):
        try:
            assert both_entered.wait(4)
            with lock:
                assert len(started) == 2 and len(set(started)) == 2
            assert app.state.workers.available()
            assert sum(row.status == "PROCESSING" for cid in ids for row in chat_rows(engine, cid)) == 2
        finally:
            release.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            if sum(row.role == "assistant" for cid in ids for row in chat_rows(engine, cid)) == 4:
                break
            sleep(0.02)
        assert sum(row.role == "assistant" for cid in ids for row in chat_rows(engine, cid)) == 4
    assert not any(t.is_alive() for t in app.state.workers._threads)
