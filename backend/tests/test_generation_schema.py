"""Offline schema/DDL and SQL-subset truth-table checks; never opens a database."""

import importlib.util
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import CheckConstraint, UniqueConstraint
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.db.models import Conversation, Message
from app.llm.types import ModelErrorCode
from tests import schema_guard as guard
from tests.test_f4_constraint_alignment import fake_guard_connection, snapshots


@pytest.fixture
def migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0003_generation_queue.py"
    spec = importlib.util.spec_from_file_location("generation_revision", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeMigrationConnection:
    def __init__(self, *, pending=False):
        self.responses = [[(190000,)], *snapshots()[1:6], [], [(pending,)]]
        self.ddl = []
        self.locked = False

    def exec_driver_sql(self, statement):
        if statement.startswith("LOCK TABLE"):
            assert "ACCESS EXCLUSIVE MODE" in statement
            self.locked = True
            return []
        if statement.lstrip().startswith("SELECT"):
            return self.responses.pop(0)
        assert self.locked and not self.responses
        assert statement.startswith(("ALTER TABLE public.", "CREATE INDEX", "CREATE UNIQUE INDEX"))
        self.ddl.append(statement)
        return []


def fake_op(migration, conn, offline=False):
    migration.op = SimpleNamespace(
        get_context=lambda: SimpleNamespace(as_sql=offline),
        get_bind=Mock(return_value=conn),
    )


def test_migration_only_additive_after_frozen_baseline(migration):
    conn = FakeMigrationConnection()
    fake_op(migration, conn)
    migration.upgrade()
    assert conn.ddl == list(migration._DDL)
    assert len(conn.ddl) == 10
    # No rewrite, deletion, stamping or backfill: existing terminal rows can
    # retain their fields, with new message fields null and counter default 0.
    assert all(not re.search(r"\b(DROP|DELETE|UPDATE|INSERT|TRUNCATE)\b", d) for d in conn.ddl)
    assert "BIGINT DEFAULT 0 NOT NULL" in conn.ddl[0]
    assert "DEFAULT" not in conn.ddl[1] and "NOT NULL" not in conn.ddl[1]


@pytest.mark.parametrize("damage", [
    "version", "tables", "column_collision", "revision", "constraint",
    "not_null", "index", "name_collision", "pending", "processing",
])
def test_precondition_rejects_before_ddl(migration, damage):
    conn = FakeMigrationConnection()
    rows = conn.responses
    if damage == "version":
        rows[0] = [(160000,)]
    elif damage == "tables":
        rows[1].append(("unexpected", "r"))
    elif damage == "column_collision":
        rows[2].append(("messages", "idempotency_key", "uuid", False, None))
    elif damage == "revision":
        rows[3] = [("0001_initial",)]
    elif damage == "constraint":
        rows[4][0] = (*rows[4][0][:4], False, *rows[4][0][5:])
    elif damage == "not_null":
        rows[4].pop()
    elif damage == "index":
        rows[5].pop()
    elif damage == "name_collision":
        rows[6] = [("uq_messages_idempotency_key",)]
    else:
        rows[7] = [(True,)]  # EXISTS either unresolved legacy status
    fake_op(migration, conn)
    with pytest.raises(RuntimeError):
        migration.upgrade()
    assert conn.ddl == []


def test_offline_and_downgrade_fail_closed(migration):
    fake_op(migration, None, offline=True)
    with pytest.raises(RuntimeError, match="online"):
        migration.upgrade()
    with pytest.raises(RuntimeError, match="disabled"):
        migration.downgrade()
    migration.op.get_bind.assert_not_called()


def test_frozen_baseline_matches_accepted_guard(migration):
    for name in ("_COLUMNS", "_CONSTRAINTS", "_NOT_NULL", "_INDEXES"):
        assert getattr(migration, name) == getattr(guard, name)


def test_orm_ddl_names_types_and_predicates(migration):
    dialect = postgresql.dialect()
    conv, msg = Conversation.__table__, Message.__table__
    assert str(conv.c.last_generation_sequence.type.compile(dialect=dialect)) == "BIGINT"
    assert not conv.c.last_generation_sequence.nullable
    assert str(conv.c.last_generation_sequence.server_default.arg) == "0"
    fields = {"idempotency_key": "UUID", "generation_sequence": "BIGINT",
              "generation_admitted_at": "TIMESTAMP WITH TIME ZONE",
              "failure_code": "VARCHAR(32)", "failure_retryable": "BOOLEAN"}
    for name, sql_type in fields.items():
        assert msg.c[name].nullable and msg.c[name].server_default is None
        assert str(msg.c[name].type.compile(dialect=dialect)) == sql_type
    checks = {c.name: str(c.sqltext) for c in msg.constraints if isinstance(c, CheckConstraint)}
    for name in ("generation_admission", "active_fields", "failure_metadata"):
        assert checks["ck_messages_" + name] == getattr(migration, name.upper())
    assert set(re.findall(r"'([A-Z_]+)'", migration.FAILURE_METADATA)) - {"FAILED"} == {
        code.value for code in ModelErrorCode
    }
    assert {c.name for c in conv.constraints if isinstance(c, CheckConstraint)} == {
        "ck_conversations_last_generation_sequence"
    }
    unique, = [c for c in msg.constraints if isinstance(c, UniqueConstraint)]
    assert unique.name == "uq_messages_idempotency_key"
    assert list(unique.columns.keys()) == ["idempotency_key"]
    assert unique.dialect_options["postgresql"]["nulls_not_distinct"] is None
    indexes = {
        "uq_messages_generation_sequence": (True, ["conversation_id", "generation_sequence"],
                                             "generation_sequence IS NOT NULL"),
        "uq_messages_conversation_processing": (True, ["conversation_id"],
                                                "role = 'user' AND status = 'PROCESSING'"),
        "ix_messages_generation_head": (False, ["conversation_id", "generation_sequence"],
                                        "role = 'user' AND status IN ('PENDING', 'PROCESSING')"),
    }
    for index in msg.indexes:
        if index.name in indexes:
            unique_flag, keys, predicate = indexes[index.name]
            assert (index.unique, list(index.columns.keys()),
                    str(index.dialect_options["postgresql"]["where"])) == (unique_flag, keys, predicate)
            sql = str(CreateIndex(index).compile(dialect=dialect))
            assert sql.replace(" ON messages ", " ON public.messages ") in migration._DDL
    ddl = str(CreateTable(msg).compile(dialect=dialect))
    assert "CONSTRAINT uq_messages_idempotency_key UNIQUE (idempotency_key)" in ddl
    assert "NULLS NOT DISTINCT" not in ddl
    assert "ck_messages_ck_messages_" not in ddl
    assert len(guard._COLUMNS_0003) == 19
    assert len(guard._CONSTRAINTS_0003) + len(guard._NOT_NULL_0003) == 25
    assert len(guard._INDEXES_0003) == 11


def new_snapshots():
    rows = snapshots()
    rows[2] = [(*key, *value) for key, value in guard._COLUMNS_0003.items()]
    rows[3] = [("0003_generation_queue",)]
    rows[4] = [
        (*key, *value, True, False, False, None, 1)
        for key, value in guard._CONSTRAINTS_0003.items()
    ] + [
        (*key, "n", "NOT NULL " + col, True, False, False, col, 1)
        for key, col in guard._NOT_NULL_0003.items()
    ]
    rows[5] = [
        (*key, unique, primary, True, True,
         f"CREATE {'UNIQUE ' if unique else ''}INDEX {key[1]} ON public.{key[0]} "
         f"USING btree ({cols})" + (f" WHERE {pred}" if pred else ""), pred)
        for key, (unique, primary, cols, pred) in guard._INDEXES_0003.items()
    ]
    return rows


def test_0003_schema_guard_accepts_exact_fake_snapshot():
    rows = new_snapshots()
    assert guard.verify_isolated_schema(fake_guard_connection(rows))
    assert not rows


@pytest.mark.parametrize("damage", ["old_revision", "column", "nn", "check", "unique",
                                    "index", "predicate", "invalid", "rows"])
def test_0003_guard_rejects_fake_drift(damage):
    rows = new_snapshots()
    if damage == "old_revision":
        rows[3] = [("0002_align_check_names",)]
    elif damage == "column":
        rows[2].pop()
    elif damage == "rows":
        rows[6] = [(1, 0)]
    elif damage in ("nn", "check", "unique"):
        name = {"nn": "conversations_last_generation_sequence_not_null",
                "check": "ck_messages_failure_metadata", "unique": "uq_messages_idempotency_key"}[damage]
        pos = next(i for i, r in enumerate(rows[4]) if r[1] == name)
        if damage == "check":
            row = rows[4][pos]
            rows[4][pos] = (*row[:3], "CHECK (true)", *row[4:])
        else:
            rows[4].pop(pos)
    else:
        pos = next(i for i, r in enumerate(rows[5]) if r[1] == "uq_messages_conversation_processing")
        row = rows[5][pos]
        if damage == "index":
            rows[5].pop(pos)
        elif damage == "predicate":
            rows[5][pos] = (*row[:7], None)
        else:
            rows[5][pos] = (*row[:4], False, *row[5:])
    assert not guard.verify_isolated_schema(fake_guard_connection(rows))


# A deliberately limited SQL boolean interpreter for these frozen predicates,
# not a DB or general SQL parser. It exercises the literal expressions with
# three-valued logic (CHECK accepts UNKNOWN), independent of PostgreSQL.
def evaluate(sql, row):
    tokens = re.findall(r"'[^']*'|<>|>=|=|>|[(),]|\d+|[A-Za-z_]\w*", sql)
    assert "".join(tokens) == re.sub(r"\s+", "", sql)
    pos = 0

    def peek():
        return tokens[pos] if pos < len(tokens) else None

    def take(expected=None):
        nonlocal pos
        token = peek()
        assert token is not None and (expected is None or token == expected)
        pos += 1
        return token

    def value():
        token = take()
        if token.startswith("'"):
            return token[1:-1]
        if token.isdigit():
            return int(token)
        return row[token]

    def conjunction(a, b):
        return False if False in (a, b) else None if None in (a, b) else True

    def disjunction(a, b):
        return True if True in (a, b) else None if None in (a, b) else False

    def atom():
        if peek() == "(":
            take("(")
            result = either()
            take(")")
            return result
        if peek() == "isfinite":
            take()
            take("(")
            v = value()
            take(")")
            return None if v is None else v not in ("infinity", "-infinity")
        a = value()
        op = take()
        if op == "IS":
            invert = peek() == "NOT"
            if invert:
                take("NOT")
            take("NULL")
            return (a is not None) if invert else (a is None)
        if op == "IN":
            take("(")
            vals = [value()]
            while peek() == ",":
                take(",")
                vals.append(value())
            take(")")
            return None if a is None else a in vals
        b = value()
        if a is None or b is None:
            return None
        if op == "=":
            return a == b
        if op == "<>":
            return a != b
        if op == ">":
            return a > b
        assert op == ">="
        return a >= b

    def both():
        result = atom()
        while peek() == "AND":
            take()
            result = conjunction(result, atom())
        return result

    def either():
        result = both()
        while peek() == "OR":
            take()
            result = disjunction(result, both())
        return result

    result = either()
    assert pos == len(tokens)
    return result


NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)
LEGACY = dict(role="user", status="COMPLETED", idempotency_key=None,
              generation_sequence=None, generation_admitted_at=None,
              failure_code=None, failure_retryable=None, generation_attempt_id=None,
              processing_started_at=None)
ADMITTED = dict(LEGACY, status="PENDING", idempotency_key="key", generation_sequence=1,
                generation_admitted_at=NOW)


@pytest.mark.parametrize("changes,valid", [
    ({}, True),
    ({"generation_sequence": None}, False),
    ({"generation_admitted_at": None}, False),
    ({"generation_sequence": 0}, False),
    ({"generation_sequence": -1}, False),
    ({"generation_admitted_at": "infinity"}, False),
    ({"generation_attempt_id": "token"}, False),
    ({"processing_started_at": NOW}, False),
    ({"status": "PROCESSING"}, True),  # explicitly reserved (null pair)
    ({"status": "PROCESSING", "generation_attempt_id": "token"}, False),
    ({"status": "PROCESSING", "processing_started_at": NOW}, False),
    ({"status": "PROCESSING", "generation_attempt_id": "token", "processing_started_at": NOW}, True),
    ({"status": "PROCESSING", "generation_attempt_id": "token", "processing_started_at": "-infinity"}, False),
    ({"status": "FAILED"}, False),
    ({"status": "FAILED", "failure_code": "TIMEOUT"}, False),
    ({"status": "FAILED", "failure_retryable": False}, False),
    ({"status": "FAILED", "failure_code": "raw exception", "failure_retryable": True}, False),
    ({"status": "FAILED", "failure_code": "TIMEOUT", "failure_retryable": False}, True),
    ({"status": "PENDING", "failure_code": "TIMEOUT", "failure_retryable": True}, False),
    ({"status": "COMPLETED", "failure_code": "TIMEOUT", "failure_retryable": True}, False),
    ({"role": "assistant", "status": "COMPLETED"}, False),
    ({"idempotency_key": None}, True),  # legacy keyless retry; new Send requires API key
])
def test_admission_active_and_failure_truth_table(migration, changes, valid):
    row = dict(ADMITTED, **changes)
    values = [evaluate(expr, row) for expr in (
        migration.GENERATION_ADMISSION, migration.ACTIVE_FIELDS, migration.FAILURE_METADATA)]
    assert None not in values  # role/status are NOT NULL in the existing schema
    assert all(v is not False for v in values) == valid


@pytest.mark.parametrize("changes,valid", [
    ({}, True),
    ({"status": "FAILED"}, True),
    ({"status": "PENDING"}, False),
    ({"status": "PROCESSING"}, False),
    ({"idempotency_key": "key"}, False),
    ({"role": "assistant"}, True),
    ({"role": "assistant", "failure_retryable": False}, False),
    ({"role": "assistant", "failure_code": "TIMEOUT"}, False),
    ({"role": "assistant", "idempotency_key": "key"}, False),
    ({"role": "assistant", "generation_admitted_at": NOW}, False),
    ({"role": "assistant", "generation_sequence": 1, "generation_admitted_at": NOW}, False),
    ({"generation_attempt_id": "old", "processing_started_at": NOW}, True),
    ({"status": "FAILED", "generation_attempt_id": "old", "processing_started_at": NOW}, True),
])
def test_legacy_terminal_and_assistant_truth_table(migration, changes, valid):
    row = dict(LEGACY, **changes)
    values = [evaluate(expr, row) for expr in (
        migration.GENERATION_ADMISSION, migration.ACTIVE_FIELDS,
        migration.FAILURE_METADATA)]
    assert None not in values
    assert all(v is not False for v in values) == valid


@pytest.mark.parametrize("counter,expected", [(0, True), (1, True), (-1, False)])
def test_counter_truth_table(counter, expected):
    assert evaluate("last_generation_sequence >= 0", {"last_generation_sequence": counter}) == expected


def test_simulated_unique_and_head_predicates():
    msg = Message.__table__
    indexes = {idx.name: idx for idx in msg.indexes}

    def collisions(name, rows):
        idx = indexes[name]
        predicate = str(idx.dialect_options["postgresql"]["where"])
        keys = [tuple(row[c.name] for c in idx.columns) for row in rows
                if evaluate(predicate, row) is True]
        keys = [key for key in keys if None not in key]
        return len(keys) != len(set(keys))

    a = dict(ADMITTED, conversation_id="a")
    b = dict(a, conversation_id="b")
    # Ordinary global UNIQUE semantics; no conversation component and nulls distinct.
    unique, = [c for c in msg.constraints if isinstance(c, UniqueConstraint)]
    assert list(unique.columns.keys()) == ["idempotency_key"]
    def key_collision(rows):
        keys = [row["idempotency_key"] for row in rows if row["idempotency_key"] is not None]
        return len(keys) != len(set(keys))
    assert key_collision([a, b])
    assert not key_collision([a, dict(b, idempotency_key="another")])
    assert not key_collision([dict(a, idempotency_key=None), dict(b, idempotency_key=None)])
    assert not collisions("uq_messages_generation_sequence", [a, b])
    assert collisions("uq_messages_generation_sequence", [a, dict(a, idempotency_key="other")])
    assert not collisions("uq_messages_generation_sequence", [
        dict(a, generation_sequence=None), dict(a, generation_sequence=None)
    ])
    running = dict(a, status="PROCESSING", generation_attempt_id="owner", processing_started_at=NOW)
    reserved = dict(a, status="PROCESSING", generation_sequence=2, idempotency_key="other")
    assert collisions("uq_messages_conversation_processing", [running, reserved])
    assert collisions("uq_messages_conversation_processing", [
        reserved, dict(reserved, generation_sequence=3)
    ])
    assert not collisions("uq_messages_conversation_processing", [running, dict(reserved, conversation_id="b")])
    assert not collisions("uq_messages_conversation_processing", [running, a])
    predicate = str(indexes["ix_messages_generation_head"].dialect_options["postgresql"]["where"])
    assert evaluate(predicate, a) and evaluate(predicate, reserved)
    assert not evaluate(predicate, dict(a, status="FAILED"))
