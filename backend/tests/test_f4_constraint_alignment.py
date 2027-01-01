"""Offline tests: no application startup, credentials or database connections."""

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import CheckConstraint

from app.db.base import Base
from tests import schema_guard as guard


@pytest.fixture
def migration():
    path = Path(__file__).resolve().parents[1] / "alembic/versions/0002_align_check_names.py"
    spec = importlib.util.spec_from_file_location("f4_revision", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeCatalog:
    def __init__(self, migration):
        self.rows = [
            (i, old, "c", definition, True, False, False)
            for i, (old, _, definition) in enumerate(migration._CHECKS, 1)
        ]
        self.rows.append((9, "pk_messages", "p", "PRIMARY KEY (id)", True, False, False))
        self.renames = []
        self.locked = False
        self.corrupt_after = False

    def exec_driver_sql(self, sql):
        if sql == "LOCK TABLE public.messages IN ACCESS EXCLUSIVE MODE":
            self.locked = True
            return []
        assert self.locked
        if sql.lstrip().startswith("SELECT"):
            result = self.rows.copy()
            if self.corrupt_after and len(self.renames) == 4:
                result.pop()
            return result
        match = re.fullmatch(
            r'ALTER TABLE public.messages RENAME CONSTRAINT "([a-z_]+)" TO "([a-z_]+)"', sql
        )
        assert match is not None
        old, new = match.groups()
        assert new not in {row[1] for row in self.rows}
        assert old in {row[1] for row in self.rows}
        self.renames.append((old, new))
        self.rows = [(r[0], new, *r[2:]) if r[1] == old else r for r in self.rows]
        return []


def fake_op(migration, catalog, *, offline=False):
    migration.op = SimpleNamespace(
        get_context=lambda: SimpleNamespace(as_sql=offline),
        get_bind=Mock(return_value=catalog),
    )


def test_fake_upgrade_and_inverse_preserve_catalog(migration):
    catalog = FakeCatalog(migration)
    initial = catalog.rows.copy()
    fake_op(migration, catalog)
    migration.upgrade()
    expected = [
        ("ck_messages_ck_messages_" + suffix, "ck_messages_" + suffix)
        for suffix in ("role", "status", "assistant_status", "reply_association")
    ]
    assert catalog.renames == expected
    assert catalog.rows == [
        (r[0], dict(expected).get(r[1], r[1]), *r[2:]) for r in initial
    ]
    migration.downgrade()  # Pure fake catalog; no actual database downgrade.
    assert catalog.renames[4:] == [(new, old) for old, new in expected]
    assert catalog.rows == initial


@pytest.mark.parametrize("damage", [
    "missing", "type", "definition", "unvalidated", "deferrable", "deferred",
    "collision", "extra_check", "duplicate",
])
def test_preconditions_reject_before_any_rename(migration, damage):
    catalog = FakeCatalog(migration)
    row = list(catalog.rows[0])
    if damage == "missing":
        catalog.rows.pop(0)
    elif damage == "collision":
        catalog.rows.append((10, migration._CHECKS[0][1], "n", "NOT NULL role", True, False, False))
    elif damage == "extra_check":
        catalog.rows.append((10, "unexpected", "c", "CHECK (true)", True, False, False))
    elif damage == "duplicate":
        catalog.rows.append(catalog.rows[0])
    else:
        field, value = {
            "type": (2, "f"), "definition": (3, "CHECK (true)"),
            "unvalidated": (4, False), "deferrable": (5, True), "deferred": (6, True),
        }[damage]
        row[field] = value
        catalog.rows[0] = tuple(row)
    fake_op(migration, catalog)
    with pytest.raises(RuntimeError):
        migration.upgrade()
    assert catalog.renames == []


def test_post_rename_mismatch_raises(migration):
    catalog = FakeCatalog(migration)
    catalog.corrupt_after = True
    fake_op(migration, catalog)
    with pytest.raises(RuntimeError, match="post-rename"):
        migration.upgrade()


def test_offline_sql_fails_closed(migration):
    fake_op(migration, None, offline=True)
    with pytest.raises(RuntimeError, match="online catalog"):
        migration.upgrade()
    migration.op.get_bind.assert_not_called()


def snapshots():
    constraints = [
        (*key, *value, True, False, False, None, 1)
        for key, value in guard._CONSTRAINTS.items()
    ] + [
        (*key, "n", "NOT NULL " + col, True, False, False, col, 1)
        for key, col in guard._NOT_NULL.items()
    ]
    indexes = [
        (*key, unique, primary, True, True,
         f"CREATE {'UNIQUE ' if unique else ''}INDEX {key[1]} ON public.{key[0]} "
         f"USING btree ({columns})" + (f" WHERE {pred}" if pred else ""), pred)
        for key, (unique, primary, columns, pred) in guard._INDEXES.items()
    ]
    return [
        [("on", "personal_ai_brain_test", "personal_ai_app", 5433, 190000)],
        [("alembic_version", "r"), ("conversations", "r"), ("messages", "r")],
        [(*key, *value) for key, value in guard._COLUMNS.items()],
        [("0002_align_check_names",)], constraints, indexes, [(0, 0)],
    ]


def fake_guard_connection(rows):
    connection = Mock()
    def select_only(sql):
        assert sql.lstrip().startswith("SELECT")
        return rows.pop(0)
    connection.exec_driver_sql.side_effect = select_only
    return connection


def test_exact_schema_guard_accepts_expected_catalog():
    rows = snapshots()
    assert len(rows[4]) == 19 and len(rows[5]) == 7
    assert guard.verify_0002_schema(fake_guard_connection(rows))
    assert rows == []


@pytest.mark.parametrize("damage,stop_at", [
    ("identity", 1), ("read_write", 1), ("version", 1), ("extra_table", 2),
    ("column", 3), ("revision", 4), ("missing_nn", 5), ("wrong_nn_column", 5),
    ("wrong_nn_definition", 5), ("wrong_nn_key_count", 5), ("unvalidated_nn", 5),
    ("duplicate_nn", 5), ("check_definition", 5), ("old_check_name", 5),
    ("invalid_index", 6), ("index_predicate", 6), ("index_key", 6),
    ("nonempty", 7),
])
def test_schema_guard_rejects_drift(damage, stop_at):
    rows = snapshots()
    if damage == "identity":
        rows[0][0] = ("on", "personal_ai_brain", "personal_ai_app", 5433, 190000)
    elif damage == "read_write":
        rows[0][0] = ("off", *rows[0][0][1:])
    elif damage == "version":
        rows[0][0] = (*rows[0][0][:-1], 160000)
    elif damage == "extra_table":
        rows[1].append(("unexpected", "r"))
    elif damage == "column":
        rows[2].pop()
    elif damage == "revision":
        rows[3] = [("0001_initial",)]
    elif damage == "nonempty":
        rows[6] = [(1, 0)]
    else:
        i = next(i for i, row in enumerate(rows[4]) if row[2] == "n")
        if damage == "missing_nn":
            rows[4].pop(i)
        elif damage == "duplicate_nn":
            rows[4].append(rows[4][i])
        elif damage.startswith("index") or damage == "invalid_index":
            i = next(i for i, row in enumerate(rows[5]) if row[1] == "uq_messages_assistant_in_reply_to")
            row = list(rows[5][i])
            field, value = {"invalid_index": (4, False), "index_predicate": (7, None),
                            "index_key": (6, "CREATE INDEX wrong")}[damage]
            row[field] = value
            rows[5][i] = tuple(row)
        else:
            if damage in ("check_definition", "old_check_name"):
                i = next(i for i, row in enumerate(rows[4]) if row[1] == "ck_messages_role")
            row = list(rows[4][i])
            field, value = {
                "wrong_nn_column": (7, "wrong"), "wrong_nn_definition": (3, "NOT NULL wrong"),
                "wrong_nn_key_count": (8, 2), "unvalidated_nn": (4, False),
                "check_definition": (3, "CHECK (true)"),
                "old_check_name": (1, "ck_messages_ck_messages_role"),
            }[damage]
            row[field] = value
            rows[4][i] = tuple(row)
    conn = fake_guard_connection(rows)
    assert not guard.verify_0002_schema(conn)
    assert conn.exec_driver_sql.call_count == stop_at


def test_revision_chain_and_orm_names():
    backend = Path(__file__).resolve().parents[1]
    config = Config(str(backend / "alembic.ini"))
    config.set_main_option("script_location", str(backend / "alembic"))
    script = ScriptDirectory.from_config(config)
    assert script.get_heads() == ["0003_generation_queue"]
    assert [r.revision for r in script.walk_revisions()] == ["0003_generation_queue", "0002_align_check_names", "0001_initial"]
    assert script.get_revision("0003_generation_queue").down_revision == "0002_align_check_names"
    assert script.get_revision("0002_align_check_names").down_revision == "0001_initial"
    assert {c.name for c in Base.metadata.tables["messages"].constraints
            if isinstance(c, CheckConstraint)} == {
        "ck_messages_role", "ck_messages_status",
        "ck_messages_assistant_status", "ck_messages_reply_association",
        "ck_messages_generation_admission", "ck_messages_active_fields", "ck_messages_failure_metadata",
    }
