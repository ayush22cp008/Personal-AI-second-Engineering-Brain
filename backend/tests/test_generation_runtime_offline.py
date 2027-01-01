from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event, Lock
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy import select

from app.db.models import Conversation, Message
from app.db.session import CommitUnconfirmed, DatabaseManager
from app.llm.types import ModelError, ModelErrorCode
from app.repositories.chat import ChatRepository, KEY_CONSTRAINT, key_lock_number
from app.services.chat import named_key_collision, next_sequence, DatabaseInvariantError
from app.services.generation_queue import GenerationQueue, Claim
from app.services.generation_state import work_state, history_message, MAX_SEQUENCE
from app.services.generation_workers import GenerationWorkers, JOIN_SECONDS


@pytest.mark.parametrize("elapsed,expected", [(149.999, "RUNNING"), (150, "RECOVERY_REQUIRED"), (151, "RECOVERY_REQUIRED")])
def test_db_timestamp_exact_lease_boundary(elapsed, expected):
    now = datetime(2026, 12, 31, tzinfo=timezone.utc)
    msg = Message(id=uuid4(), conversation_id=uuid4(), role="user", content="synthetic", status="PROCESSING",
                  created_at=now, generation_attempt_id=uuid4(), processing_started_at=now-timedelta(seconds=elapsed))
    assert work_state(msg, now) == expected
    assert history_message(msg, now).retry_eligible is (elapsed >= 150)


def test_legacy_failure_and_reserved_marker():
    now = datetime.now(timezone.utc)
    msg = Message(id=uuid4(), conversation_id=uuid4(), role="user", content="synthetic",
                  status="FAILED", created_at=now)
    history = history_message(msg, now)
    assert history.retry_eligible and history.failure is None and history.work_state is None
    msg.status = "PROCESSING"
    assert work_state(msg, now) == "RECOVERY_QUEUED"
    assert not history_message(msg, now).retry_eligible


def test_named_unique_collision_only():
    def error(state, name):
        original = type("Original", (Exception,), {"sqlstate":state, "diag":SimpleNamespace(constraint_name=name)})()
        return IntegrityError(None, None, original)
    assert named_key_collision(error("23505", KEY_CONSTRAINT))
    assert not named_key_collision(error("23505", "uq_messages_generation_sequence"))
    assert not named_key_collision(error("23514", KEY_CONSTRAINT))


def test_sequence_never_wraps():
    row = Conversation(last_generation_sequence=MAX_SEQUENCE-1)
    assert next_sequence(row) == MAX_SEQUENCE
    with pytest.raises(DatabaseInvariantError):
        next_sequence(row)
    assert row.last_generation_sequence == MAX_SEQUENCE


def test_claim_sql_uses_conversation_skip_locked_and_no_age_budget():
    session = Mock()
    repo = ChatRepository(session)
    repo.lock_candidate()
    compiled = str(session.scalar.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE OF conversations SKIP LOCKED" in compiled
    assert "ORDER BY messages.generation_admitted_at" in compiled and "EXISTS" in compiled
    assert "processing_started_at IS NULL" in compiled and "INTERVAL" not in compiled
    key = uuid4()
    assert key_lock_number(key) == key_lock_number(key) and -(2**31) <= key_lock_number(key) < 2**31


@pytest.mark.parametrize("phase", ["flush", "commit", "ok"])
def test_transaction_commit_boundary(phase, monkeypatch):
    mgr = DatabaseManager(None)
    session = Mock()
    @contextmanager
    def fake_session():
        try:
            yield session
        finally:
            session.close()
    monkeypatch.setattr(mgr, "session", fake_session)
    error = OperationalError(None, None, Exception("synthetic-private-marker"))
    if phase != "ok":
        getattr(session, phase).side_effect = error
    def execute():
        with mgr.transaction(mutation=True):
            pass
    if phase == "flush":
        with pytest.raises(OperationalError):
            execute()
        session.rollback.assert_called_once()
        session.commit.assert_not_called()
    elif phase == "commit":
        with pytest.raises(CommitUnconfirmed) as exc:
            execute()
        assert "synthetic-private-marker" not in str(exc.value)
    else:
        execute()
        session.commit.assert_called_once()
    session.close.assert_called_once()
    statements = [str(args.args[0]) for args in session.execute.call_args_list]
    assert statements == ["SET LOCAL lock_timeout = '1s'", "SET LOCAL statement_timeout = '3s'"]


def test_unconfirmed_claim_never_invokes_model(monkeypatch):
    q = GenerationQueue(DatabaseManager(None))
    monkeypatch.setattr(q, "claim", Mock(side_effect=CommitUnconfirmed()))
    fake = Mock()
    with pytest.raises(CommitUnconfirmed):
        q.run_one(lambda: False, fake)
    fake.assert_not_called()


@pytest.mark.parametrize("failure", [False, True])
def test_finalization_fault_does_not_invoke_twice(monkeypatch, failure):
    q = GenerationQueue(DatabaseManager(None))
    claim = Claim(uuid4(), uuid4(), uuid4(), "synthetic")
    monkeypatch.setattr(q, "claim", Mock(return_value=claim))
    monkeypatch.setattr(q, "finish", Mock(side_effect=CommitUnconfirmed()))
    model = Mock()
    if failure:
        model.generate_single_turn.side_effect = ModelError(ModelErrorCode.TIMEOUT, "private")
    else:
        model.generate_single_turn.return_value = SimpleNamespace(content="ok")
    factory = Mock(return_value=model)
    with pytest.raises(CommitUnconfirmed):
        q.run_one(lambda: False, factory)
    factory.assert_called_once()
    model.generate_single_turn.assert_called_once_with("synthetic")
    q.finish.assert_called_once()


def test_two_busy_workers_available_stop_and_independent_disposal(monkeypatch):
    release, entered = Event(), Event()
    lock = Lock()
    managers = []
    running = []
    def database_factory():
        manager = Mock()
        with lock:
            managers.append(manager)
        return manager
    def run_one(self, stopping, factory):
        with lock:
            running.append(self.database)
            if len(running) == 2:
                entered.set()
        assert release.wait(3)
        return False
    monkeypatch.setattr(GenerationQueue, "run_one", run_one)
    cohort = GenerationWorkers(database_factory, Mock())
    assert not cohort.available() and JOIN_SECONDS == 5
    cohort.start()
    try:
        assert entered.wait(2) and cohort.available()
        assert len(managers) == 2 and len(running) == 2
        for manager in managers:
            manager.dispose.assert_not_called()
        with pytest.raises(RuntimeError):
            cohort.start()
    finally:
        release.set()
        cohort.stop()
    assert not cohort.available() and not any(t.is_alive() for t in cohort._threads)
    for manager in managers:
        manager.dispose.assert_called_once()


def test_one_live_worker_is_available_and_worker_fault_logs_are_sanitized(monkeypatch, caplog):
    entered = Event()
    lock = Lock()
    count = [0]
    manager = Mock()
    def factory():
        with lock:
            count[0] += 1
            if count[0] == 1:
                raise RuntimeError("synthetic-private-marker")
        return manager
    def faulty(*args):
        entered.set()
        raise RuntimeError("synthetic-private-marker")
    monkeypatch.setattr(GenerationQueue, "run_one", faulty)
    cohort = GenerationWorkers(factory, Mock())
    cohort.start()
    try:
        assert entered.wait(2) and cohort.available()
        deadline = monotonic() + 1
        while sum(t.is_alive() for t in cohort._threads) != 1 and monotonic() < deadline:
            sleep(.01)
        assert sum(t.is_alive() for t in cohort._threads) == 1
        assert "synthetic-private-marker" not in caplog.text
    finally:
        cohort.stop()
    manager.dispose.assert_called_once()


def test_shared_join_budget_and_no_new_cohort_while_lingering(monkeypatch):
    import app.services.generation_workers as worker_module
    monkeypatch.setattr(worker_module, "JOIN_SECONDS", .05)
    release, entered = Event(), Event()
    lock = Lock()
    count = [0]
    def blocked(*args):
        with lock:
            count[0] += 1
            if count[0] == 2:
                entered.set()
        assert release.wait(2)
        return True
    monkeypatch.setattr(GenerationQueue, "run_one", blocked)
    cohort = GenerationWorkers(Mock(side_effect=lambda: Mock()), Mock())
    cohort.start()
    try:
        assert entered.wait(1)
        started = monotonic()
        cohort.stop()
        assert monotonic()-started < .5 and not cohort.available()
        assert any(t.is_alive() for t in cohort._threads)
        with pytest.raises(RuntimeError):
            cohort.start()
    finally:
        release.set()
        for thread in cohort._threads:
            thread.join(2)
    assert not any(t.is_alive() for t in cohort._threads)
