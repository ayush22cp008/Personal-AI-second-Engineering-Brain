"""Prepared PG19 integration cases. Execute only after authorized 0003 cutover."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import uuid4

import pytest
from tests.local_client import LocalTestClient as TestClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.db.models import Conversation, Message
from app.db.session import DatabaseManager
from app.llm.types import ModelError, ModelErrorCode
from app.repositories.chat import ChatRepository
from app.services.chat import ChatFault, ChatService
from app.services.generation_queue import GenerationQueue
from tests.test_chat import (
    FakeModelClient, app_with_fake, assert_chat_error, chat_database, chat_rows, send, step,
)
from tests.test_chat_retry import add_conversation, age, assert_postgres_blocking, claim, retry


def snapshot(engine, cid):
    """Compare all persisted fields, including counter, updated_at and audit values."""
    with Session(engine) as session:
        conv = session.get(Conversation, cid)
        rows = session.scalars(select(Message).where(Message.conversation_id == cid)
                               .order_by(Message.id)).all()
        return (tuple(getattr(conv, c.name) for c in Conversation.__table__.columns),
                tuple(tuple(getattr(row, c.name) for c in Message.__table__.columns) for row in rows))


def counter(engine, cid):
    with Session(engine) as session:
        return session.get(Conversation, cid).last_generation_sequence


def fault(call, code):
    with pytest.raises(ChatFault) as caught:
        call()
    assert caught.value.error.error_code == code
    return caught.value.error


@pytest.mark.parametrize("compatible", [True, False])
def test_named_key_backstop_rolls_back_entire_admission(isolated_database, monkeypatch, compatible):
    url, engine, owned = isolated_database
    loser = add_conversation(engine, owned)
    winner = loser if compatible else add_conversation(engine, owned)
    key = uuid4()
    db = DatabaseManager(url)
    service = ChatService(db, lambda: True)
    try:
        accepted = service.send(winner, "same", key)
        before = snapshot(engine, loser)
        original = ChatRepository.replay
        lookups = []
        # Deliberately hide the committed winner for the two initial reads to
        # exercise the defensive backstop; the INSERT and rejection are real PG.
        def missed(repo, requested):
            lookups.append(repo.session)
            result = original(repo, requested)
            assert result is not None
            return None if len(lookups) <= 2 else result
        monkeypatch.setattr(ChatRepository, "replay", missed)
        original_add = ChatRepository.add_pending
        violations = []
        def observe_add(repo, *args):
            try:
                return original_add(repo, *args)
            except IntegrityError as exc:
                violations.append((exc.orig.sqlstate, exc.orig.diag.constraint_name))
                raise
        monkeypatch.setattr(ChatRepository, "add_pending", observe_add)
        if compatible:
            assert service.send(loser, "same", key) == accepted
        else:
            error = fault(lambda: service.send(loser, "same", key), "IDEMPOTENCY_CONFLICT")
            assert error.message_id is None and error.status is None
        assert violations == [("23505", "uq_messages_idempotency_key")]
        assert len(lookups) == 3 and lookups[0] is lookups[1] and lookups[2] is not lookups[0]
        assert snapshot(engine, loser) == before
        assert len(chat_rows(engine, winner)) == 1
    finally:
        db.dispose()


def test_other_unique_violation_is_not_replayed(chat_database):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    service = ChatService(db, lambda: True)
    try:
        service.send(cid, "first", uuid4())
        # Deliberate test-only counter corruption forces a different real unique
        # violation. The guard still describes the exact schema; full rollback
        # must occur and the error must not be treated as key replay.
        with engine.begin() as connection:
            connection.execute(update(Conversation).where(Conversation.id == cid)
                               .values(last_generation_sequence=0))
        before = snapshot(engine, cid)
        with pytest.raises(IntegrityError) as caught:
            service.send(cid, "second", uuid4())
        assert (caught.value.orig.sqlstate, caught.value.orig.diag.constraint_name) == (
            "23505", "uq_messages_generation_sequence")
        assert snapshot(engine, cid) == before
    finally:
        db.dispose()


@pytest.mark.parametrize("operation", ["send", "retry"])
def test_real_lock_timeout_refusal_is_safe_and_read_only(chat_database, operation, caplog):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    model = FakeModelClient()
    app = app_with_fake(model, url)
    try:
        service, q = ChatService(db, lambda: True), GenerationQueue(db)
        if operation == "retry":
            mid = service.send(cid, "stored", uuid4()).message_id
            assert q.finish(claim(q), failure=ModelError(ModelErrorCode.TIMEOUT, "synthetic"))
        before = snapshot(engine, cid)
        with TestClient(app) as client:
            with Session(engine) as holder, holder.begin():
                holder.scalar(select(Conversation).where(Conversation.id == cid).with_for_update())
                response = send(client, cid, "synthetic-private-marker") if operation == "send" else retry(client, mid)
                assert_chat_error(response, 503, "DATABASE_UNAVAILABLE", retryable=True)
            assert "sqlstate=55P03" in caplog.text
        assert "synthetic-private-marker" not in response.text + caplog.text
        assert snapshot(engine, cid) == before and not model.requests
    finally:
        db.dispose()


@pytest.mark.parametrize("operation", ["send", "failed_retry", "stale_retry"])
@pytest.mark.parametrize("durable", [False, True])
def test_unconfirmed_commit_reconciles_actual_durable_state(chat_database, monkeypatch, operation, durable):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    model = FakeModelClient()
    app = app_with_fake(model, url)
    key = uuid4()
    try:
        service = ChatService(db, lambda: True)
        queue = GenerationQueue(db)
        if operation != "send":
            mid = service.send(cid, "same", key).message_id
            old = claim(queue)
            if operation == "failed_retry":
                assert queue.finish(old, failure=ModelError(ModelErrorCode.TIMEOUT, "private"))
            else:
                age(engine, mid, 151)
        before = snapshot(engine, cid)
        with TestClient(app) as client:
            api_engine = app.state.database.get_engine()
            original = Session.commit
            injected = []
            def interrupted(session):
                if session.bind is api_engine and not injected:
                    injected.append(True)
                    if durable:
                        original(session)  # the real transaction commits before acknowledgement is lost
                    raise RuntimeError("synthetic-private-marker")
                return original(session)
            with monkeypatch.context() as patch:
                patch.setattr(Session, "commit", interrupted)
                response = send(client, cid, "same", key) if operation == "send" else retry(client, mid)
            assert injected == [True]
            assert_chat_error(response, 503, "SUBMISSION_OUTCOME_UNKNOWN", retryable=operation == "send")
            assert "synthetic-private-marker" not in response.text
            history = client.get(f"/api/v1/conversations/{cid}")
            assert history.status_code == 200
            rows = history.json()["messages"]
            if not durable:
                assert snapshot(engine, cid) == before
            if operation == "send":
                assert len(rows) == int(durable)
                ack = send(client, cid, "same", key)
                assert ack.status_code == 202
                if durable:
                    assert ack.json()["message_id"] == rows[0]["id"]
                assert counter(engine, cid) == 1 and len(chat_rows(engine, cid)) == 1
            else:
                assert len(rows) == 1 and rows[0]["id"] == str(mid)
                assert rows[0]["work_state"] == (
                    ("QUEUED" if operation == "failed_retry" else "RECOVERY_QUEUED")
                    if durable else (None if operation == "failed_retry" else "RECOVERY_REQUIRED")
                )
                # No blind retransmission. History reveals the outcome and whether
                # a new explicit Retry is eligible.
                assert rows[0]["retry_eligible"] is (not durable)
                assert counter(engine, cid) == (2 if durable and operation == "failed_retry" else 1)
                if durable and operation == "stale_retry":
                    assert not queue.finish(old, content="obsolete")
            assert not model.requests
    finally:
        db.dispose()


def conversation_race(engine, monkeypatch, first, second):
    """Hold the first actual conversation lock; observe the second PG PID waiting."""
    locked, entered, release = Event(), Event(), Event()
    pids = {}
    original = ChatRepository.lock_conversation
    def controlled(repo, cid):
        pid = repo.session.scalar(select(func.pg_backend_pid()))
        if not locked.is_set():
            result = original(repo, cid)
            assert result is not None
            pids["first"] = pid
            locked.set()
            assert release.wait(3)
            return result
        pids["second"] = pid
        entered.set()
        return original(repo, cid)
    with monkeypatch.context() as patch:
        patch.setattr(ChatRepository, "lock_conversation", controlled)
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(first)]
            try:
                assert locked.wait(3)
                calls.append(pool.submit(second))
                assert entered.wait(3)
                assert pids["first"] != pids["second"]
                assert_postgres_blocking(engine, pids["second"], pids["first"])
            finally:
                release.set()
            outcomes = []
            for item in calls:
                try:
                    outcomes.append(item.result(timeout=5))
                except ChatFault as exc:
                    outcomes.append(exc)
            return outcomes


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("near_full", [False, True])
def test_distinct_send_fifo_and_capacity_race(chat_database, monkeypatch, active, near_full):
    url, engine, cid = chat_database
    a, b = DatabaseManager(url), DatabaseManager(url)
    sa, sb = ChatService(a, lambda: True), ChatService(b, lambda: True)
    q = GenerationQueue(a)
    try:
        owner = None
        if active:
            sa.send(cid, "owner", uuid4())
            owner = claim(q)
        if near_full:
            for _ in range(4):
                sa.send(cid, "waiting", uuid4())
        base = counter(engine, cid)
        keys = [uuid4(), uuid4()]
        first, second = conversation_race(engine, monkeypatch,
            lambda: sa.send(cid, "same", keys[0]), lambda: sb.send(cid, "same", keys[1]))
        assert first.idempotency_key == keys[0]
        if near_full:
            assert isinstance(second, ChatFault) and second.error.error_code == "QUEUE_FULL"
            assert counter(engine, cid) == base + 1
        else:
            assert second.idempotency_key == keys[1] and first.message_id != second.message_id
            assert counter(engine, cid) == base + 2
        rows = chat_rows(engine, cid)
        pending = sorted((r for r in rows if r.status == "PENDING"), key=lambda r: r.generation_sequence)
        assert len(pending) == (5 if near_full else 2)
        assert pending[(-1 if near_full else -2)].id == first.message_id
        assert [r.generation_sequence for r in pending] == list(range(2 if active else 1, counter(engine, cid) + 1))
        if owner:
            assert q.claim(lambda: False) is None
            assert q.finish(owner, content="owner output")
        for row in pending:
            head = claim(q)
            assert head.message_id == row.id
            assert q.claim(lambda: False) is None
            assert q.finish(head, content="output")
        assert q.claim(lambda: False) is None
    finally:
        a.dispose()
        b.dispose()


@pytest.mark.parametrize("stale", [False, True])
def test_concurrent_retry_has_one_durable_transition(chat_database, monkeypatch, stale):
    url, engine, cid = chat_database
    a, b = DatabaseManager(url), DatabaseManager(url)
    sa, sb = ChatService(a, lambda: True), ChatService(b, lambda: True)
    q = GenerationQueue(a)
    try:
        ack = sa.send(cid, "same", uuid4())
        old = claim(q)
        if stale:
            age(engine, old.message_id, 151)
        else:
            assert q.finish(old, failure=ModelError(ModelErrorCode.TIMEOUT, "private"))
        first, second = conversation_race(engine, monkeypatch,
            lambda: sa.retry(ack.message_id), lambda: sb.retry(ack.message_id))
        assert first == second
        assert first.work_state == ("RECOVERY_QUEUED" if stale else "QUEUED")
        assert counter(engine, cid) == (1 if stale else 2)
        new = claim(q)
        assert new.message_id == old.message_id and new.attempt_id != old.attempt_id
        assert not q.finish(old, content="obsolete")
        assert q.claim(lambda: False) is None
        assert q.finish(new, content="owned")
        assert len(chat_rows(engine, cid)) == 2
    finally:
        a.dispose()
        b.dispose()


@pytest.mark.parametrize("retry_first", [False, True])
@pytest.mark.parametrize("failure", [False, True])
def test_terminal_vs_recovery_lock_orders(chat_database, monkeypatch, retry_first, failure):
    url, engine, cid = chat_database
    a, b = DatabaseManager(url), DatabaseManager(url)
    service, q = ChatService(a, lambda: True), GenerationQueue(b)
    try:
        ack = service.send(cid, "same", uuid4())
        old = claim(q)
        age(engine, old.message_id, 151)
        result = (dict(failure=ModelError(ModelErrorCode.TIMEOUT, "private"))
                  if failure else dict(content="old owner output"))
        recover = lambda: service.retry(ack.message_id)
        finish = lambda: q.finish(old, **result)
        if retry_first:
            reservation, finalized = conversation_race(engine, monkeypatch, recover, finish)
            assert reservation.work_state == "RECOVERY_QUEUED" and finalized is False
            assert counter(engine, cid) == 1
        else:
            finalized, reservation = conversation_race(engine, monkeypatch, finish, recover)
            assert finalized is True
            if not failure:
                assert isinstance(reservation, ChatFault)
                assert reservation.error.error_code == "MESSAGE_STATE_CONFLICT"
                assert len(chat_rows(engine, cid)) == 2
                assert q.claim(lambda: False) is None
                return
            assert reservation.work_state == "QUEUED" and counter(engine, cid) == 2
        new = claim(q)
        assert new.message_id == old.message_id and new.attempt_id != old.attempt_id
        assert not q.finish(old, **result)
        assert q.finish(new, content="new owner output")
        user, = [r for r in chat_rows(engine, cid) if r.role == "user"]
        assert user.generation_attempt_id == new.attempt_id and user.status == "COMPLETED"
        assert len(chat_rows(engine, cid)) == 2
    finally:
        a.dispose()
        b.dispose()


@pytest.mark.parametrize("delta_us,eligible", [(-1, False), (0, True), (1, True)])
def test_real_pg_clock_exact_retry_boundary(chat_database, monkeypatch, delta_us, eligible):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    service, q = ChatService(db, lambda: True), GenerationQueue(db)
    try:
        ack = service.send(cid, "same", uuid4())
        old = claim(q)
        original = ChatRepository.now
        def anchored(repo):
            # Real database clock sampled AFTER conversation lock. Anchor the
            # stored timestamp to that exact sample inside the same transaction,
            # rather than depend on sleep precision or the client clock.
            now = original(repo)
            started = now - timedelta(seconds=150, microseconds=delta_us)
            repo.session.execute(update(Message).where(Message.id == ack.message_id)
                                 .values(processing_started_at=started))
            assert repo.session.scalar(select(Message.processing_started_at)
                                       .where(Message.id == ack.message_id)) == started
            return now
        with monkeypatch.context() as patch:
            patch.setattr(ChatRepository, "now", anchored)
            if eligible:
                assert service.retry(ack.message_id).work_state == "RECOVERY_QUEUED"
            else:
                fault(lambda: service.retry(ack.message_id), "MESSAGE_STATE_CONFLICT")
        user, = chat_rows(engine, cid)
        assert user.generation_attempt_id == (None if eligible else old.attempt_id)
        assert counter(engine, cid) == 1
    finally:
        db.dispose()


def test_all_replays_at_full_capacity_are_read_only(chat_database):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    app = app_with_fake(FakeModelClient(), url)
    try:
        service, q = ChatService(db, lambda: True), GenerationQueue(db)
        completed, failed, running = [service.send(cid, "same", uuid4()) for _ in range(3)]
        assert q.finish(claim(q), content="completed output")
        assert q.finish(claim(q), failure=ModelError(ModelErrorCode.TIMEOUT, "private", retryable=True))
        owner = claim(q)
        assert owner.message_id == running.message_id
        pending = [service.send(cid, "same", uuid4()) for _ in range(5)]
        with TestClient(app) as client:
            app.state.workers.stop()
            before = snapshot(engine, cid)
            for ack, state in ((pending[0], "QUEUED"), (running, "RUNNING")):
                res = send(client, cid, "same", ack.idempotency_key)
                assert res.status_code == 202 and res.json()["work_state"] == state
            res = send(client, cid, "same", completed.idempotency_key)
            assert res.status_code == 200 and res.json()["user_message"]["id"] == str(completed.message_id)
            assert_chat_error(send(client, cid, "same", failed.idempotency_key), 409, "SUBMISSION_FAILED",
                              message_id=failed.message_id, status="FAILED", retry_eligible=True,
                              failure={"code": "TIMEOUT", "provider_retryable": True})
            assert snapshot(engine, cid) == before
            age(engine, owner.message_id, 151)
            before = snapshot(engine, cid)
            res = send(client, cid, "same", running.idempotency_key)
            assert res.status_code == 202 and res.json()["work_state"] == "RECOVERY_REQUIRED"
            assert res.json()["retry_eligible"] is True
            assert snapshot(engine, cid) == before
            app.state.workers.start()
            assert retry(client, owner.message_id).json()["work_state"] == "RECOVERY_QUEUED"
            app.state.workers.stop()
            before = snapshot(engine, cid)
            assert send(client, cid, "same", running.idempotency_key).json()["work_state"] == "RECOVERY_QUEUED"
            history = client.get(f"/api/v1/conversations/{cid}").json()["messages"]
            assert len(history) == 9
            assert [(r["created_at"], r["id"]) for r in history] == sorted((r["created_at"], r["id"]) for r in history)
            assert all("generation_attempt_id" not in r and "generation_sequence" not in r for r in history)
            assert snapshot(engine, cid) == before
    finally:
        db.dispose()


def test_legacy_failed_retry_preserves_keyless_user_and_history(chat_database):
    url, engine, cid = chat_database
    with Session(engine) as session, session.begin():
        legacy = Message(conversation_id=cid, role="user", content="legacy text", status="FAILED")
        session.add(legacy)
        session.flush()
        mid, created = legacy.id, legacy.created_at
    model = FakeModelClient()
    app = app_with_fake(model, url)
    with TestClient(app) as client:
        history = client.get(f"/api/v1/conversations/{cid}").json()["messages"]
        assert len(history) == 1 and history[0]["retry_eligible"] is True and history[0]["failure"] is None
        res = retry(client, mid)
        assert res.status_code == 202 and res.json()["idempotency_key"] is None
        assert res.json()["message_id"] == str(mid) and res.json()["work_state"] == "QUEUED"
        assert step(app, url)
    user, = [r for r in chat_rows(engine, cid) if r.role == "user"]
    assert user.id == mid and user.content == "legacy text" and user.created_at == created
    assert user.idempotency_key is None and user.generation_sequence == 1 and user.status == "COMPLETED"
    assert len(model.requests) == 1 and model.requests[0].messages[-1].content == "legacy text"
    assert len(chat_rows(engine, cid)) == 2


def test_retry_claim_and_reply_faults_leave_recoverable_same_user(chat_database, monkeypatch):
    url, engine, cid = chat_database
    db = DatabaseManager(url)
    service, q = ChatService(db, lambda: True), GenerationQueue(db)
    model = FakeModelClient()
    app = app_with_fake(model, url)
    try:
        ack = service.send(cid, "stored", uuid4())
        old = claim(q)
        assert q.finish(old, failure=ModelError(ModelErrorCode.TIMEOUT, "private"))
        assert service.retry(ack.message_id).work_state == "QUEUED"
        before = snapshot(engine, cid)
        def fail_claim(*args):
            raise OperationalError(None, None, Exception("synthetic-private"))
        with monkeypatch.context() as patch:
            patch.setattr(ChatRepository, "claim", fail_claim)
            with pytest.raises(OperationalError):
                step(app, url)
        assert snapshot(engine, cid) == before and not model.requests
        add_reply = ChatRepository.add_reply
        def fail_reply(repo, user, content):
            assert user.status == "COMPLETED"
            return add_reply(repo, user, None)  # real NOT NULL violation after terminal UPDATE
        with monkeypatch.context() as patch:
            patch.setattr(ChatRepository, "add_reply", fail_reply)
            with pytest.raises(IntegrityError) as caught:
                step(app, url)
        assert caught.value.orig.sqlstate == "23502"
        user, = chat_rows(engine, cid)
        assert user.status == "PROCESSING" and user.id == ack.message_id and len(model.requests) == 1
        assert not step(app, url)
        age(engine, user.id, 151)
        assert service.retry(user.id).work_state == "RECOVERY_QUEUED"
        assert step(app, url)
        assert len(model.requests) == 2 and all(r.messages[-1].content == "stored" for r in model.requests)
        assert len(chat_rows(engine, cid)) == 2 and counter(engine, cid) == 2
    finally:
        db.dispose()


@pytest.mark.parametrize("unexpected_failure", [False, True])
def test_fake_inference_result_cannot_write_after_replacement(chat_database, unexpected_failure):
    url, engine, cid = chat_database
    worker, replacement = DatabaseManager(url), DatabaseManager(url)
    service, q = ChatService(replacement, lambda: True), GenerationQueue(replacement)
    try:
        ack = service.send(cid, "stored", uuid4())
        new_claims = []
        def supersede():
            assert worker.get_engine().pool.checkedout() == 0
            age(engine, ack.message_id, 151)
            assert service.retry(ack.message_id).work_state == "RECOVERY_QUEUED"
            new_claims.append(claim(q))
            if unexpected_failure:
                raise RuntimeError("synthetic-private")
        model = FakeModelClient(supersede)
        assert step(app_with_fake(model, url), url, manager=worker)
        assert len(new_claims) == 1 and len(model.requests) == 1
        user, = chat_rows(engine, cid)
        assert user.status == "PROCESSING" and user.generation_attempt_id == new_claims[0].attempt_id
        assert user.failure_code is None and user.failure_retryable is None
        assert q.finish(new_claims[0], content="new owner")
        assistant, = [r for r in chat_rows(engine, cid) if r.role == "assistant"]
        assert assistant.content == "new owner" and assistant.in_reply_to_message_id == ack.message_id
    finally:
        worker.dispose()
        replacement.dispose()
