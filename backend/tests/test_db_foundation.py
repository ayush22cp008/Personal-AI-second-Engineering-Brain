from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from tests.local_client import LocalTestClient as TestClient

from app.config import Settings, load_settings
from app.db import models  # noqa: F401
from app.db.base import Base
from app.db.session import DatabaseManager, DatabaseUnavailableError
from app.application import create_app


def _settings(database_url: str | None = None) -> Settings:
    return Settings(
        app_name="Test App",
        app_env="production",
        groq_api_key="",
        groq_model="openai/gpt-oss-120b",
        model_timeout_seconds=30.0,
        model_max_retries=2,
        model_retry_after_cap_seconds=30.0,
        model_max_output_tokens=2048,
        model_reasoning_effort="medium",
        model_max_total_duration_seconds=90.0,
        database_url=database_url,
    )


def test_database_url_optional_in_load_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.config.load_dotenv", lambda: None)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    assert load_settings().database_url is None

    monkeypatch.setenv("DATABASE_URL", "   ")
    assert load_settings().database_url is None


def test_health_works_without_database_url_and_with_database_url_lazily() -> None:
    for db_url in (None, "postgresql+psycopg://user:pass@localhost:5433/unused"):
        with patch("app.db.session.create_engine") as mock_create_engine:
            app = create_app(settings=_settings(db_url))
            client = TestClient(app)
            resp = client.get("/api/v1/health")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}
            mock_create_engine.assert_not_called()


def test_database_manager_raises_safe_error_when_unconfigured() -> None:
    mgr = DatabaseManager(None)
    assert mgr.is_configured is False
    with pytest.raises(DatabaseUnavailableError, match="not configured"):
        mgr.get_engine()


def test_database_manager_lazy_engine_uses_hide_parameters_and_closes_session() -> None:
    fake_engine = MagicMock()
    fake_session = MagicMock()
    fake_factory = MagicMock(return_value=fake_session)
    mgr = DatabaseManager("postgresql+psycopg://u:p@localhost:5433/test_db")

    with (
        patch("app.db.session.create_engine", return_value=fake_engine) as mock_engine,
        patch("app.db.session.sessionmaker", return_value=fake_factory),
    ):
        mock_engine.assert_not_called()
        with mgr.session() as db:
            assert db is fake_session
        mock_engine.assert_called_once()
        assert mock_engine.call_args.kwargs["hide_parameters"] is True
        fake_session.close.assert_called_once()
        mgr.dispose()
        fake_engine.dispose.assert_called_once()


def test_metadata_contains_approved_tables_constraints_and_indexes() -> None:
    tables = Base.metadata.tables
    assert set(tables.keys()) == {"conversations", "messages"}

    conv_cols = set(tables["conversations"].columns.keys())
    assert conv_cols == {"id", "created_at", "updated_at", "last_generation_sequence"}

    msg_table = tables["messages"]
    assert set(msg_table.columns.keys()) == {
        "id",
        "conversation_id",
        "role",
        "content",
        "status",
        "in_reply_to_message_id",
        "generation_attempt_id",
        "processing_started_at",
        "created_at",
        "idempotency_key", "generation_sequence", "generation_admitted_at",
        "failure_code", "failure_retryable",
    }

    index_names = {idx.name for idx in msg_table.indexes}
    assert "uq_messages_assistant_in_reply_to" in index_names
    assert "ix_messages_conversation_created_at_id" in index_names
    assert "ix_messages_status_processing_started_at" in index_names
    assert {"uq_messages_generation_sequence", "uq_messages_conversation_processing",
            "ix_messages_generation_head"} <= index_names

    check_names = {
        c.name for c in msg_table.constraints if c.name and c.name.startswith("ck_messages_")
    }
    assert {
        "ck_messages_role",
        "ck_messages_status",
        "ck_messages_assistant_status",
        "ck_messages_reply_association",
        "ck_messages_generation_admission", "ck_messages_active_fields", "ck_messages_failure_metadata",
    } == check_names


def test_alembic_config_discovers_generation_revision() -> None:
    alembic_ini = Path(__file__).resolve().parent.parent / "alembic.ini"
    cfg = Config(str(alembic_ini))
    script = ScriptDirectory.from_config(cfg)
    assert script.get_current_head() == "0003_generation_queue"
    assert script.get_revision("0003_generation_queue").down_revision == "0002_align_check_names"
    assert script.get_revision("0002_align_check_names").down_revision == "0001_initial"
    assert script.get_revision("0001_initial").down_revision is None
