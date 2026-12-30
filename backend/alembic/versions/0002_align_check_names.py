"""Align the four historical CHECK constraint names without changing their definitions.

Revision ID: 0002_align_check_names
Revises: 0001_initial
Create Date: 2026-12-31
"""

from alembic import op

revision = "0002_align_check_names"
down_revision = "0001_initial"
branch_labels = None
depends_on = None

# PostgreSQL 19 catalog definitions observed on the accepted 0001 schema.
# Keep these frozen in the revision, independent of future ORM changes.
_CHECKS = (
    (
        "ck_messages_ck_messages_role",
        "ck_messages_role",
        "CHECK (role::text = ANY (ARRAY['user'::character varying, "
        "'assistant'::character varying]::text[]))",
    ),
    (
        "ck_messages_ck_messages_status",
        "ck_messages_status",
        "CHECK (status::text = ANY (ARRAY['PENDING'::character varying, "
        "'PROCESSING'::character varying, 'COMPLETED'::character varying, "
        "'FAILED'::character varying]::text[]))",
    ),
    (
        "ck_messages_ck_messages_assistant_status",
        "ck_messages_assistant_status",
        "CHECK (role::text <> 'assistant'::text OR status::text = 'COMPLETED'::text)",
    ),
    (
        "ck_messages_ck_messages_reply_association",
        "ck_messages_reply_association",
        "CHECK (role::text = 'assistant'::text AND in_reply_to_message_id IS NOT NULL "
        "OR role::text = 'user'::text AND in_reply_to_message_id IS NULL)",
    ),
)

_CATALOG = """
SELECT con.oid, con.conname, con.contype,
       pg_catalog.pg_get_constraintdef(con.oid, true),
       con.convalidated, con.condeferrable, con.condeferred
FROM pg_catalog.pg_constraint AS con
JOIN pg_catalog.pg_class AS tbl ON tbl.oid = con.conrelid
JOIN pg_catalog.pg_namespace AS ns ON ns.oid = tbl.relnamespace
WHERE ns.nspname = 'public' AND tbl.relname = 'messages'
ORDER BY con.conname
"""


def _snapshot(connection):
    rows = [tuple(row) for row in connection.exec_driver_sql(_CATALOG)]
    result = {row[1]: (row[0], *row[2:]) for row in rows}
    if len(result) != len(rows):
        raise RuntimeError("F4 constraint inventory contains duplicate names.")
    return result


def _align(*, reverse: bool) -> None:
    if op.get_context().as_sql:
        raise RuntimeError("F4 alignment requires online catalog preconditions.")

    connection = op.get_bind()
    # The transaction-scoped table lock prevents a concurrent schema change
    # between the catalog checks and the in-place renames.
    connection.exec_driver_sql("LOCK TABLE public.messages IN ACCESS EXCLUSIVE MODE")
    before = _snapshot(connection)
    mappings = [
        (new, old, definition) if reverse else (old, new, definition)
        for old, new, definition in _CHECKS
    ]
    expected_checks = {source for source, _, _ in mappings}
    if {name for name, row in before.items() if row[1] == "c"} != expected_checks:
        raise RuntimeError("F4 CHECK constraint inventory does not match the expected revision.")

    for source, target, definition in mappings:
        if (
            source not in before
            or before[source][1:] != ("c", definition, True, False, False)
            or target in before
        ):
            raise RuntimeError("F4 constraint definition, flags, or rename target mismatch.")

    expected = before.copy()
    for source, target, _ in mappings:
        # Both identifiers come exclusively from the frozen literal mapping.
        # Direct PostgreSQL SQL avoids Alembic's naming-convention expansion.
        connection.exec_driver_sql(
            f'ALTER TABLE public.messages RENAME CONSTRAINT "{source}" TO "{target}"'
        )
        expected[target] = expected.pop(source)

    # The same OIDs, definitions and flags must remain, including non-CHECK
    # constraints. Raising here causes the enclosing Alembic transaction to
    # roll back all four renames.
    if _snapshot(connection) != expected:
        raise RuntimeError("F4 post-rename constraint preservation check failed.")


def upgrade() -> None:
    _align(reverse=False)


def downgrade() -> None:
    _align(reverse=True)
