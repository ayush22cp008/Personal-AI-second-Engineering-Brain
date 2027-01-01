"""Add durable generation admission fields; requires coherent backend cutover.

Revision ID: 0003_generation_queue
Revises: 0002_align_check_names
Create Date: 2026-12-31
"""
from alembic import op

revision = "0003_generation_queue"
down_revision = "0002_align_check_names"
branch_labels = None
depends_on = None

# Frozen PostgreSQL 19 catalog from the accepted 0002 checkpoint.
_COLUMNS = {
    ("alembic_version", "version_num"): ("character varying(32)", True, None),
    ("conversations", "id"): ("uuid", True, None),
    ("conversations", "created_at"): ("timestamp with time zone", True, "now()"),
    ("conversations", "updated_at"): ("timestamp with time zone", True, "now()"),
    ("messages", "id"): ("uuid", True, None),
    ("messages", "conversation_id"): ("uuid", True, None),
    ("messages", "role"): ("character varying(16)", True, None),
    ("messages", "content"): ("text", True, None),
    ("messages", "status"): ("character varying(16)", True, None),
    ("messages", "in_reply_to_message_id"): ("uuid", False, None),
    ("messages", "generation_attempt_id"): ("uuid", False, None),
    ("messages", "processing_started_at"): ("timestamp with time zone", False, None),
    ("messages", "created_at"): ("timestamp with time zone", True, "now()"),
}

_CONSTRAINTS = {
    ("alembic_version", "alembic_version_pkc"): ("p", "PRIMARY KEY (version_num)"),
    ("conversations", "pk_conversations"): ("p", "PRIMARY KEY (id)"),
    ("messages", "pk_messages"): ("p", "PRIMARY KEY (id)"),
    ("messages", "fk_messages_conversation_id_conversations"): (
        "f", "FOREIGN KEY (conversation_id) REFERENCES conversations(id)",
    ),
    ("messages", "fk_messages_in_reply_to_message_id_messages"): (
        "f", "FOREIGN KEY (in_reply_to_message_id) REFERENCES messages(id)",
    ),
    ("messages", "ck_messages_role"): (
        "c", "CHECK (role::text = ANY (ARRAY['user'::character varying, "
        "'assistant'::character varying]::text[]))",
    ),
    ("messages", "ck_messages_status"): (
        "c", "CHECK (status::text = ANY (ARRAY['PENDING'::character varying, "
        "'PROCESSING'::character varying, 'COMPLETED'::character varying, "
        "'FAILED'::character varying]::text[]))",
    ),
    ("messages", "ck_messages_assistant_status"): (
        "c", "CHECK (role::text <> 'assistant'::text OR status::text = 'COMPLETED'::text)",
    ),
    ("messages", "ck_messages_reply_association"): (
        "c", "CHECK (role::text = 'assistant'::text AND in_reply_to_message_id IS NOT NULL "
        "OR role::text = 'user'::text AND in_reply_to_message_id IS NULL)",
    ),
}

_NOT_NULL = {
    (table, f"{table}_{column}_not_null"): column
    for (table, column), (_, not_null, _) in _COLUMNS.items()
    if not_null
}

# Include the three primary-key indexes in the complete catalog inventory.
_INDEXES = {
    ("alembic_version", "alembic_version_pkc"): (True, True, "version_num", None),
    ("conversations", "pk_conversations"): (True, True, "id", None),
    ("conversations", "ix_conversations_updated_at"): (False, False, "updated_at", None),
    ("messages", "pk_messages"): (True, True, "id", None),
    ("messages", "ix_messages_conversation_created_at_id"): (
        False, False, "conversation_id, created_at, id", None,
    ),
    ("messages", "ix_messages_status_processing_started_at"): (
        False, False, "status, processing_started_at", None,
    ),
    ("messages", "uq_messages_assistant_in_reply_to"): (
        True, False, "in_reply_to_message_id", "((role)::text = 'assistant'::text)",
    ),
}


def _rows(connection, query):
    return [tuple(row) for row in connection.exec_driver_sql(query)]


def _baseline_matches(connection):
    tables = _rows(connection, """
        SELECT c.relname, c.relkind
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','f','S')
    """)
    if sorted(tables) != [
        ("alembic_version", "r"), ("conversations", "r"), ("messages", "r"),
    ]:
        return False

    columns = _rows(connection, """
        SELECT c.relname, a.attname,
               pg_catalog.format_type(a.atttypid, a.atttypmod), a.attnotnull,
               pg_catalog.pg_get_expr(d.adbin, d.adrelid)
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_catalog.pg_attribute a ON a.attrelid = c.oid
        LEFT JOIN pg_catalog.pg_attrdef d
            ON d.adrelid = c.oid AND d.adnum = a.attnum
        WHERE n.nspname = 'public' AND c.relkind = 'r'
          AND a.attnum > 0 AND NOT a.attisdropped
    """)
    if len(columns) != len(_COLUMNS) or {
        row[:2]: row[2:] for row in columns
    } != _COLUMNS:
        return False

    if _rows(connection, "SELECT version_num FROM public.alembic_version") != [
        ("0002_align_check_names",),
    ]:
        return False

    constraints = _rows(connection, """
        SELECT c.relname, co.conname, co.contype,
               pg_catalog.pg_get_constraintdef(co.oid, true),
               co.convalidated, co.condeferrable, co.condeferred,
               a.attname, cardinality(co.conkey)
        FROM pg_catalog.pg_constraint co
        JOIN pg_catalog.pg_class c ON c.oid = co.conrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
        LEFT JOIN pg_catalog.pg_attribute a
            ON a.attrelid = c.oid AND a.attnum = co.conkey[1] AND co.contype = 'n'
        WHERE n.nspname = 'public'
    """)
    if not all(row[4:7] == (True, False, False) for row in constraints):
        return False
    other = [row for row in constraints if row[2] != "n"]
    if len(other) != len(_CONSTRAINTS) or {
        row[:2]: row[2:4] for row in other
    } != _CONSTRAINTS:
        return False
    not_null = [row for row in constraints if row[2] == "n"]
    if (
        len(not_null) != len(_NOT_NULL)
        or {row[:2]: row[7] for row in not_null} != _NOT_NULL
        or not all(
            row[8] == 1 and row[7] is not None and row[3] == "NOT NULL " + row[7]
            for row in not_null
        )
    ):
        return False

    indexes = _rows(connection, """
        SELECT t.relname, i.relname, x.indisunique, x.indisprimary,
               x.indisvalid, x.indisready, pg_catalog.pg_get_indexdef(i.oid),
               pg_catalog.pg_get_expr(x.indpred, x.indrelid)
        FROM pg_catalog.pg_index x
        JOIN pg_catalog.pg_class t ON t.oid = x.indrelid
        JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid
        JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace
        WHERE n.nspname = 'public'
    """)
    if len(indexes) != len(_INDEXES) or {row[:2] for row in indexes} != set(_INDEXES):
        return False
    for table, name, unique, primary, valid, ready, definition, predicate in indexes:
        expected_unique, expected_primary, keys, expected_predicate = _INDEXES[table, name]
        expected_definition = (
            f"CREATE {'UNIQUE ' if expected_unique else ''}INDEX {name} "
            f"ON public.{table} USING btree ({keys})"
        )
        if expected_predicate is not None:
            expected_definition += f" WHERE {expected_predicate}"
        if (
            (unique, primary, valid, ready) != (expected_unique, expected_primary, True, True)
            or definition != expected_definition
            or predicate != expected_predicate
        ):
            return False

    return True


# Frozen schema expressions; never import mutable application enums or metadata.
GENERATION_ADMISSION = (
    '(generation_sequence IS NULL AND generation_admitted_at IS NULL OR generation_sequence IS NOT '
    'NULL AND generation_sequence > 0 AND generation_admitted_at IS NOT NULL AND '
    "isfinite(generation_admitted_at)) AND (role <> 'user' OR status <> 'PENDING' AND status <> "
    "'PROCESSING' OR generation_sequence IS NOT NULL) AND (role <> 'assistant' OR idempotency_key "
    'IS NULL AND generation_sequence IS NULL AND generation_admitted_at IS NULL AND failure_code '
    "IS NULL AND failure_retryable IS NULL) AND (idempotency_key IS NULL OR role = 'user' AND "
    'generation_sequence IS NOT NULL)'
)

ACTIVE_FIELDS = (
    "(status <> 'PENDING' OR generation_attempt_id IS NULL AND processing_started_at IS NULL) AND "
    "(status <> 'PROCESSING' OR generation_attempt_id IS NULL AND processing_started_at IS NULL OR "
    'generation_attempt_id IS NOT NULL AND processing_started_at IS NOT NULL AND '
    'isfinite(processing_started_at))'
)

FAILURE_METADATA = (
    "(failure_code IS NULL AND failure_retryable IS NULL OR role = 'user' AND status = 'FAILED' "
    "AND failure_code IS NOT NULL AND failure_code IN ('CONFIGURATION_ERROR', 'AUTH_ERROR', "
    "'INVALID_REQUEST', 'RATE_LIMITED', 'TIMEOUT', 'TRANSIENT_FAILURE', 'EMPTY_OUTPUT', "
    "'TRUNCATED_OUTPUT', 'PROVIDER_ERROR') AND failure_retryable IS NOT NULL) AND (role <> 'user' "
    "OR status <> 'FAILED' OR generation_sequence IS NULL OR failure_code IS NOT NULL AND "
    'failure_retryable IS NOT NULL)'
)


_PRECHECK_COLLISIONS = """
SELECT c.relname
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = 'public' AND c.relname IN (
    'uq_messages_idempotency_key', 'uq_messages_generation_sequence',
    'uq_messages_conversation_processing', 'ix_messages_generation_head'
)
"""

_DDL = (
    "ALTER TABLE public.conversations ADD COLUMN last_generation_sequence BIGINT DEFAULT 0 NOT NULL",
    "ALTER TABLE public.messages ADD COLUMN idempotency_key UUID, "
    "ADD COLUMN generation_sequence BIGINT, ADD COLUMN generation_admitted_at TIMESTAMPTZ, "
    "ADD COLUMN failure_code VARCHAR(32), ADD COLUMN failure_retryable BOOLEAN",
    "ALTER TABLE public.conversations ADD CONSTRAINT ck_conversations_last_generation_sequence "
    "CHECK (last_generation_sequence >= 0)",
    "ALTER TABLE public.messages ADD CONSTRAINT ck_messages_generation_admission CHECK (" + GENERATION_ADMISSION + ")",
    "ALTER TABLE public.messages ADD CONSTRAINT ck_messages_active_fields CHECK (" + ACTIVE_FIELDS + ")",
    "ALTER TABLE public.messages ADD CONSTRAINT ck_messages_failure_metadata CHECK (" + FAILURE_METADATA + ")",
    "ALTER TABLE public.messages ADD CONSTRAINT uq_messages_idempotency_key UNIQUE (idempotency_key)",
    "CREATE UNIQUE INDEX uq_messages_generation_sequence ON public.messages "
    "(conversation_id, generation_sequence) WHERE generation_sequence IS NOT NULL",
    "CREATE UNIQUE INDEX uq_messages_conversation_processing ON public.messages "
    "(conversation_id) WHERE role = 'user' AND status = 'PROCESSING'",
    "CREATE INDEX ix_messages_generation_head ON public.messages "
    "(conversation_id, generation_sequence) WHERE role = 'user' AND status IN ('PENDING', 'PROCESSING')",
)


def upgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("0003 requires online catalog and legacy-row preconditions.")
    connection = op.get_bind()
    versions = _rows(connection, "SELECT current_setting('server_version_num')::int")
    if len(versions) != 1 or not 190000 <= versions[0][0] < 200000:
        raise RuntimeError("0003 requires PostgreSQL 19.")
    # Prevent writes/schema change between preflight and DDL. The outer
    # transaction and separately approved execution runbook bound lock waiting.
    connection.exec_driver_sql(
        "LOCK TABLE public.alembic_version, public.conversations, public.messages IN ACCESS EXCLUSIVE MODE"
    )
    if not _baseline_matches(connection) or _rows(connection, _PRECHECK_COLLISIONS):
        raise RuntimeError("0003 expected 0002 catalog or new-name collision mismatch.")
    if _rows(connection, """
        SELECT EXISTS (
            SELECT 1 FROM public.messages WHERE status IN ('PENDING', 'PROCESSING')
        )
    """) != [(False,)]:
        raise RuntimeError("0003 refuses unresolved legacy messages; no backfill or reclassification.")
    for statement in _DDL:
        connection.exec_driver_sql(statement)


def downgrade() -> None:
    # Dropping these fields can erase submission identity and admitted work;
    # no automatic downgrade is supported, even for an apparently empty DB.
    raise RuntimeError("0003 downgrade is intentionally disabled; requires separately reviewed recovery.")
