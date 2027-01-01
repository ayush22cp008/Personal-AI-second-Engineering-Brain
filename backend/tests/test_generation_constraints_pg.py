"""Real PostgreSQL constraint/rollback proofs; no migration or provider calls."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, literal_column, select, update
from sqlalchemy.exc import IntegrityError

from app.db.models import Conversation, Message
from tests.test_chat import chat_rows
from tests.test_chat_retry import add_conversation, assert_postgres_blocking
from tests.test_generation_transactions_pg import snapshot

ADMISSION = "ck_messages_generation_admission"
ACTIVE = "ck_messages_active_fields"
FAILURE = "ck_messages_failure_metadata"


def row(cid, **changes):
    return dict(id=uuid4(), conversation_id=cid, role="user", content="synthetic",
                status="PENDING", generation_sequence=1, idempotency_key=uuid4(),
                generation_admitted_at=func.clock_timestamp()) | changes


@pytest.mark.parametrize("changes,name", [
    ({"generation_sequence": None}, ADMISSION),
    ({"generation_admitted_at": None}, ADMISSION),
    ({"generation_sequence": 0}, ADMISSION),
    ({"generation_sequence": -1}, ADMISSION),
    ({"generation_admitted_at": literal_column("'infinity'::timestamptz")}, ADMISSION),
    ({"generation_attempt_id": uuid4()}, ACTIVE),
    ({"processing_started_at": func.clock_timestamp()}, ACTIVE),
    ({"status": "PROCESSING", "generation_attempt_id": uuid4()}, ACTIVE),
    ({"status": "PROCESSING", "processing_started_at": func.clock_timestamp()}, ACTIVE),
    ({"status": "PROCESSING", "generation_attempt_id": uuid4(),
      "processing_started_at": literal_column("'-infinity'::timestamptz")}, ACTIVE),
    ({"status": "FAILED"}, FAILURE),
    ({"status": "FAILED", "failure_code": "TIMEOUT"}, FAILURE),
    ({"status": "FAILED", "failure_retryable": False}, FAILURE),
    ({"status": "FAILED", "failure_code": "raw exception", "failure_retryable": True}, FAILURE),
    ({"failure_code": "TIMEOUT", "failure_retryable": True}, FAILURE),
    ({"status": "COMPLETED", "failure_code": "TIMEOUT", "failure_retryable": True}, FAILURE),
    ({"status": "PROCESSING", "generation_sequence": None,
      "generation_admitted_at": None, "idempotency_key": None}, ADMISSION),
    ({"status": "COMPLETED", "generation_sequence": None,
      "generation_admitted_at": None}, ADMISSION),
])
def test_real_check_violation_rolls_back_counter_and_message(isolated_database, changes, name):
    _, engine, owned = isolated_database
    cid = add_conversation(engine, owned)
    before = snapshot(engine, cid)
    with pytest.raises(IntegrityError) as caught:
        with engine.begin() as connection:
            connection.execute(update(Conversation).where(Conversation.id == cid)
                               .values(last_generation_sequence=1, updated_at=func.clock_timestamp()))
            connection.execute(insert(Message).values(**row(cid, **changes)))
    assert (caught.value.orig.sqlstate, caught.value.orig.diag.constraint_name) == ("23514", name)
    assert snapshot(engine, cid) == before


def test_real_legacy_nulls_assistant_fields_and_counter(isolated_database):
    _, engine, owned = isolated_database
    a, b = [add_conversation(engine, owned) for _ in range(2)]
    u, f, other = uuid4(), uuid4(), uuid4()
    legacy = dict(generation_sequence=None, generation_admitted_at=None, idempotency_key=None)
    with engine.begin() as connection:
        for cid, mid, status in ((a, u, "COMPLETED"), (a, f, "FAILED"), (b, other, "COMPLETED")):
            connection.execute(insert(Message).values(**row(cid, id=mid, status=status, **legacy)))
        connection.execute(insert(Message).values(**row(a, role="assistant", status="COMPLETED",
                                                        in_reply_to_message_id=u, **legacy)))
        # Equal sequences across conversations, multiple NULL keys, keyless
        # admitted legacy retries and reserved PROCESSING all remain legal.
        connection.execute(insert(Message).values(**row(a, status="PROCESSING", idempotency_key=None)))
        connection.execute(insert(Message).values(**row(b, status="FAILED", idempotency_key=None,
                                                        failure_code="TIMEOUT", failure_retryable=False)))
        connection.execute(update(Conversation).where(Conversation.id.in_([a, b]))
                           .values(last_generation_sequence=1))
    before = snapshot(engine, a)
    with pytest.raises(IntegrityError) as caught:
        with engine.begin() as connection:
            connection.execute(update(Conversation).where(Conversation.id == a).values(last_generation_sequence=-1))
    assert (caught.value.orig.sqlstate, caught.value.orig.diag.constraint_name) == (
        "23514", "ck_conversations_last_generation_sequence")
    for invalid in (dict(idempotency_key=uuid4()), dict(generation_sequence=2, generation_admitted_at=func.clock_timestamp()),
                    dict(failure_retryable=False), dict(failure_code="TIMEOUT")):
        fields = legacy | invalid
        with pytest.raises(IntegrityError) as caught:
            with engine.begin() as connection:
                # Use an unlinked user to isolate the CHECK from reply uniqueness.
                connection.execute(insert(Message).values(**row(a, role="assistant", status="COMPLETED",
                                                                in_reply_to_message_id=f, **fields)))
        assert caught.value.orig.sqlstate == "23514"
        assert caught.value.orig.diag.constraint_name in {ADMISSION, FAILURE}
        assert snapshot(engine, a) == before
    assert len(chat_rows(engine, a)) == 4 and len(chat_rows(engine, b)) == 2


@pytest.mark.parametrize("index", ["uq_messages_idempotency_key", "uq_messages_generation_sequence",
                                    "uq_messages_conversation_processing", "uq_messages_assistant_in_reply_to"])
@pytest.mark.parametrize("commit_winner", [False, True])
def test_real_unique_race_commit_or_rollback(isolated_database, index, commit_winner):
    _, engine, owned = isolated_database
    a, b = [add_conversation(engine, owned) for _ in range(2)]
    key, parent = uuid4(), uuid4()
    if index == "uq_messages_idempotency_key":
        first, second = row(a, idempotency_key=key), row(b, idempotency_key=key)
    elif index == "uq_messages_generation_sequence":
        first, second = row(a), row(a)
    elif index == "uq_messages_conversation_processing":
        first = row(a, status="PROCESSING", generation_attempt_id=uuid4(), processing_started_at=func.clock_timestamp())
        second = row(a, status="PROCESSING", generation_sequence=2)  # reserved owner
    else:
        with engine.begin() as connection:
            connection.execute(insert(Message).values(**row(a, id=parent, status="COMPLETED")))
        def assistant():
            return row(a, role="assistant", status="COMPLETED", in_reply_to_message_id=parent,
                       idempotency_key=None, generation_sequence=None, generation_admitted_at=None)
        first, second = assistant(), assistant()
    entered = Event()
    pids = {}
    def contender():
        try:
            with engine.begin() as connection:
                pids["second"] = connection.scalar(select(func.pg_backend_pid()))
                entered.set()
                connection.execute(insert(Message).values(**second))
            return None
        except IntegrityError as exc:
            return exc.orig.sqlstate, exc.orig.diag.constraint_name
    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.connect() as holder:
            tx = holder.begin()
            try:
                pids["first"] = holder.scalar(select(func.pg_backend_pid()))
                holder.execute(insert(Message).values(**first))
                future = pool.submit(contender)
                assert entered.wait(3)
                assert pids["first"] != pids["second"]
                assert_postgres_blocking(engine, pids["second"], pids["first"])
                if commit_winner:
                    tx.commit()
                else:
                    tx.rollback()
            finally:
                if tx.is_active:
                    tx.rollback()
        result = future.result(timeout=5)
    assert result == (("23505", index) if commit_winner else None)
    persisted = {r.id for cid in (a, b) for r in chat_rows(engine, cid)}
    assert (first["id"] in persisted) is commit_winner
    assert (second["id"] in persisted) is (not commit_winner)
