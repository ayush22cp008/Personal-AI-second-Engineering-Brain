"""Exact catalog expectations for the isolated PostgreSQL 19 database at 0002 and prepared 0003."""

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



# Keep the accepted 0002 expectations above unchanged. The 0003 expected
# deparse spellings below must be confirmed by a separately authorized online
# catalog inspection; exact mismatch fails closed rather than normalizing away
# operators, parentheses, predicates or casts.
_COLUMNS_0003 = {
    **_COLUMNS,
    ("conversations", "last_generation_sequence"): ("bigint", True, "0"),
    ("messages", "idempotency_key"): ("uuid", False, None),
    ("messages", "generation_sequence"): ("bigint", False, None),
    ("messages", "generation_admitted_at"): ("timestamp with time zone", False, None),
    ("messages", "failure_code"): ("character varying(32)", False, None),
    ("messages", "failure_retryable"): ("boolean", False, None),
}
_CONSTRAINTS_0003 = {
    **_CONSTRAINTS,
    ("conversations", "ck_conversations_last_generation_sequence"): (
        "c", "CHECK (last_generation_sequence >= 0)",
    ),
    ("messages", "uq_messages_idempotency_key"): ("u", "UNIQUE (idempotency_key)"),
    ("messages", "ck_messages_generation_admission"): (
        "c",
        'CHECK ((generation_sequence IS NULL AND generation_admitted_at IS NULL OR generation_sequence '
        'IS NOT NULL AND generation_sequence > 0 AND generation_admitted_at IS NOT NULL AND '
        "isfinite(generation_admitted_at)) AND (role::text <> 'user'::text OR status::text <> "
        "'PENDING'::text AND status::text <> 'PROCESSING'::text OR generation_sequence IS NOT NULL) AND "
        "(role::text <> 'assistant'::text OR idempotency_key IS NULL AND generation_sequence IS NULL "
        'AND generation_admitted_at IS NULL AND failure_code IS NULL AND failure_retryable IS NULL) AND '
        "(idempotency_key IS NULL OR role::text = 'user'::text AND generation_sequence IS NOT NULL))",
    ),
    ("messages", "ck_messages_active_fields"): (
        "c",
        "CHECK ((status::text <> 'PENDING'::text OR generation_attempt_id IS NULL AND "
        "processing_started_at IS NULL) AND (status::text <> 'PROCESSING'::text OR "
        'generation_attempt_id IS NULL AND processing_started_at IS NULL OR generation_attempt_id IS '
        'NOT NULL AND processing_started_at IS NOT NULL AND isfinite(processing_started_at)))',
    ),
    ("messages", "ck_messages_failure_metadata"): (
        "c",
        "CHECK ((failure_code IS NULL AND failure_retryable IS NULL OR role::text = 'user'::text AND "
        "status::text = 'FAILED'::text AND failure_code IS NOT NULL AND (failure_code::text = ANY "
        "(ARRAY['CONFIGURATION_ERROR'::character varying, 'AUTH_ERROR'::character varying, "
        "'INVALID_REQUEST'::character varying, 'RATE_LIMITED'::character varying, 'TIMEOUT'::character "
        "varying, 'TRANSIENT_FAILURE'::character varying, 'EMPTY_OUTPUT'::character varying, "
        "'TRUNCATED_OUTPUT'::character varying, 'PROVIDER_ERROR'::character varying]::text[])) AND "
        "failure_retryable IS NOT NULL) AND (role::text <> 'user'::text OR status::text <> "
        "'FAILED'::text OR generation_sequence IS NULL OR failure_code IS NOT NULL AND "
        'failure_retryable IS NOT NULL))',
    ),
}
_NOT_NULL_0003 = {
    **_NOT_NULL,
    ("conversations", "conversations_last_generation_sequence_not_null"): "last_generation_sequence",
}
_INDEXES_0003 = {
    **_INDEXES,
    ("messages", "uq_messages_idempotency_key"): (True, False, "idempotency_key", None),
    ("messages", "uq_messages_generation_sequence"): (
        True, False, "conversation_id, generation_sequence", "(generation_sequence IS NOT NULL)",
    ),
    ("messages", "uq_messages_conversation_processing"): (
        True, False, "conversation_id",
        "(((role)::text = 'user'::text) AND ((status)::text = 'PROCESSING'::text))",
    ),
    ("messages", "ix_messages_generation_head"): (
        False, False, "conversation_id, generation_sequence",
        "(((role)::text = 'user'::text) AND ((status)::text = ANY "
        "((ARRAY['PENDING'::character varying, 'PROCESSING'::character varying])::text[])))",
    ),
}


def verify_0002_schema(connection) -> bool:
    """The previous exact read-only empty test baseline, retained for preflight."""
    return _verify(connection, "0002_align_check_names", _COLUMNS, _CONSTRAINTS, _NOT_NULL, _INDEXES)


def verify_isolated_schema(connection) -> bool:
    """Prepared 0003 guard; do not run DB tests before coherent cutover."""
    return _verify(
        connection, "0003_generation_queue", _COLUMNS_0003, _CONSTRAINTS_0003,
        _NOT_NULL_0003, _INDEXES_0003,
    )


def _verify(connection, revision, expected_columns, expected_constraints, expected_not_null, expected_indexes):
    identity = _rows(connection, """
        SELECT current_setting('transaction_read_only'), current_database(),
               current_user, inet_server_port(),
               current_setting('server_version_num')::int
    """)
    if (
        len(identity) != 1
        or identity[0][:4] != ("on", "personal_ai_brain_test", "personal_ai_app", 5433)
        or not 190000 <= identity[0][4] < 200000
    ):
        return False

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
    if len(columns) != len(expected_columns) or {
        row[:2]: row[2:] for row in columns
    } != expected_columns:
        return False

    if _rows(connection, "SELECT version_num FROM public.alembic_version") != [
        (revision,),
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
    if len(other) != len(expected_constraints) or {
        row[:2]: row[2:4] for row in other
    } != expected_constraints:
        return False
    not_null = [row for row in constraints if row[2] == "n"]
    if (
        len(not_null) != len(expected_not_null)
        or {row[:2]: row[7] for row in not_null} != expected_not_null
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
    if len(indexes) != len(expected_indexes) or {row[:2] for row in indexes} != set(expected_indexes):
        return False
    for table, name, unique, primary, valid, ready, definition, predicate in indexes:
        expected_unique, expected_primary, keys, expected_predicate = expected_indexes[table, name]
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

    return _rows(connection, """
        SELECT (SELECT count(*) FROM public.conversations),
               (SELECT count(*) FROM public.messages)
    """) == [(0, 0)]
