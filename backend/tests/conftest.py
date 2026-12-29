import os
from pathlib import Path
from uuid import UUID

import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, delete, inspect, text
from sqlalchemy.engine import make_url

from app.db.models import Conversation, Message


@pytest.fixture
def isolated_database():
    url = os.environ.get("TEST_DATABASE_URL") or dotenv_values(
        Path(__file__).resolve().parents[1] / ".env"
    ).get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is required for isolated PostgreSQL verification")
    try:
        target = make_url(url)
        valid = (
            target.drivername == "postgresql+psycopg"
            and target.host in {"localhost", "127.0.0.1"}
            and target.port == 5433
            and target.database == "personal_ai_brain_test"
            and target.username == "personal_ai_app"
            and not target.query
        )
    except Exception:
        valid = False
    if not valid:
        pytest.fail("Test database URL does not match the approved target", pytrace=False)
    engine = None
    verified = False
    try:
        engine = create_engine(url, hide_parameters=True)
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            identity = connection.execute(text(
                "SELECT current_database(), current_user, inet_server_port(), "
                "current_setting('server_version_num')::int"
            )).one()
            tables = inspect(connection).get_table_names(schema="public")
            revision = connection.execute(text("SELECT version_num FROM alembic_version")).scalars().all()
            columns = {
                name: {column["name"] for column in inspect(connection).get_columns(name, schema="public")}
                for name in ("conversations", "messages")
            }
            constraints = {
                item["name"]
                for name in ("conversations", "messages")
                for item in (
                    inspect(connection).get_check_constraints(name, schema="public")
                    + inspect(connection).get_foreign_keys(name, schema="public")
                )
            }
            indexes = {
                item["name"]
                for name in ("conversations", "messages")
                for item in inspect(connection).get_indexes(name, schema="public")
            }
            counts = connection.execute(text(
                "SELECT (SELECT count(*) FROM conversations), (SELECT count(*) FROM messages)"
            )).one()
            verified = (
                tuple(identity[:3]) == ("personal_ai_brain_test", "personal_ai_app", 5433)
                and 190000 <= identity[3] < 200000
                and set(tables) == {"alembic_version", "conversations", "messages"}
                and revision == ["0001_initial"]
                and columns["conversations"] == {"id", "created_at", "updated_at"}
                and columns["messages"] == {
                    "id", "conversation_id", "role", "content", "status",
                    "in_reply_to_message_id", "generation_attempt_id",
                    "processing_started_at", "created_at",
                }
                and constraints == {
                    # Revision 0001_initial applies the metadata convention to its named checks.
                    "ck_messages_ck_messages_role", "ck_messages_ck_messages_status",
                    "ck_messages_ck_messages_assistant_status",
                    "ck_messages_ck_messages_reply_association",
                    "fk_messages_conversation_id_conversations",
                    "fk_messages_in_reply_to_message_id_messages",
                }
                and indexes == {
                    "ix_conversations_updated_at", "uq_messages_assistant_in_reply_to",
                    "ix_messages_conversation_created_at_id", "ix_messages_status_processing_started_at",
                }
                and tuple(counts) == (0, 0)
            )
    except Exception:
        verified = False
    if not verified:
        if engine is not None:
            engine.dispose()
        pytest.fail("Read-only test database verification failed or unexpected data exists", pytrace=False)
    owned_ids: list[UUID] = []
    try:
        yield url, engine, owned_ids
    finally:
        try:
            if owned_ids:
                with engine.begin() as connection:
                    connection.execute(delete(Message).where(Message.conversation_id.in_(owned_ids)))
                    connection.execute(delete(Conversation).where(Conversation.id.in_(owned_ids)))
        finally:
            engine.dispose()

