import os
from uuid import UUID

import pytest
from sqlalchemy import create_engine, delete
from sqlalchemy.engine import make_url

from app.db.models import Conversation, Message
from tests.schema_guard import verify_isolated_schema


class OwnedConversations(list[UUID]):
    """A fixture must not delete rows while a registered worker can mutate them."""

    def __init__(self):
        super().__init__()
        self.worker_cohorts = []


@pytest.fixture
def isolated_database():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Explicit TEST_DATABASE_URL is required for isolated PostgreSQL verification", pytrace=False)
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
        engine = create_engine(url, hide_parameters=True, pool_timeout=2,
                               connect_args={"connect_timeout": 5, "options": "-c lock_timeout=1000 -c statement_timeout=3000"})
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            verified = verify_isolated_schema(connection)
    except Exception:
        verified = False
    if not verified:
        if engine is not None:
            engine.dispose()
        pytest.fail("Read-only test database verification failed or unexpected data exists", pytrace=False)
    owned_ids = OwnedConversations()
    try:
        yield url, engine, owned_ids
    finally:
        try:
            if any(thread.is_alive() for cohort in owned_ids.worker_cohorts for thread in cohort._threads):
                pytest.fail("Worker still alive; owned-row cleanup withheld for safety", pytrace=False)
            if owned_ids:
                with engine.begin() as connection:
                    connection.execute(delete(Message).where(Message.conversation_id.in_(owned_ids)))
                    connection.execute(delete(Conversation).where(Conversation.id.in_(owned_ids)))
            with engine.connect() as connection:
                connection.exec_driver_sql("SET TRANSACTION READ ONLY")
                verified = verify_isolated_schema(connection)
            if not verified:
                pytest.fail("Isolated schema or zero-row cleanup verification failed", pytrace=False)
        finally:
            engine.dispose()
