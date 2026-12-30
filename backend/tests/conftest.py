import os
from pathlib import Path
from uuid import UUID

import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine, delete
from sqlalchemy.engine import make_url

from app.db.models import Conversation, Message
from tests.schema_guard import verify_isolated_schema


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
            verified = verify_isolated_schema(connection)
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
