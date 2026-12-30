from contextlib import contextmanager
from threading import Lock
from typing import Iterator, Optional

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.orm import Session, sessionmaker


class DatabaseUnavailableError(RuntimeError):
    """Safe, credential-free error raised when the database is not configured or unavailable."""


class DatabaseManager:
    """Lazy synchronous SQLAlchemy engine and session lifecycle manager."""

    def __init__(self, database_url: Optional[str]) -> None:
        self._database_url = (database_url or "").strip() or None
        self._engine: Optional[Engine] = None
        self._session_factory: Optional[sessionmaker[Session]] = None
        self._lock = Lock()

    @property
    def is_configured(self) -> bool:
        return self._database_url is not None

    def get_engine(self) -> Engine:
        if self._engine is not None:
            return self._engine
        if not self._database_url:
            raise DatabaseUnavailableError("Database is not configured.")
        with self._lock:
            if self._engine is None:
                try:
                    url = make_url(self._database_url)
                except (ArgumentError, ValueError):
                    raise DatabaseUnavailableError("Invalid database URL.") from None
                if url.drivername != "postgresql+psycopg":
                    raise DatabaseUnavailableError("Unsupported database driver.")
                try:
                    engine = create_engine(
                        url,
                        hide_parameters=True,
                        pool_pre_ping=True,
                    )
                except (ArgumentError, ImportError, ValueError):
                    raise DatabaseUnavailableError("Invalid database engine configuration.") from None
                self._session_factory = sessionmaker(
                    bind=engine,
                    autoflush=False,
                    expire_on_commit=False,
                )
                self._engine = engine
        return self._engine

    def get_session_factory(self) -> sessionmaker[Session]:
        if self._session_factory is None:
            self.get_engine()
        assert self._session_factory is not None
        return self._session_factory

    @contextmanager
    def session(self) -> Iterator[Session]:
        factory = self.get_session_factory()
        db_session = factory()
        try:
            yield db_session
        finally:
            db_session.close()

    def dispose(self) -> None:
        if self._engine is not None:
            self._engine.dispose()
            self._engine = None
            self._session_factory = None
