import logging
from collections.abc import Callable
from random import uniform
from threading import Event, Lock, Thread
from time import monotonic

from app.db.session import CommitUnconfirmed, DatabaseManager, DatabaseUnavailableError
from app.llm.service import ModelService
from app.services.generation_queue import GenerationQueue

from sqlalchemy.exc import SQLAlchemyError

logger = logging.getLogger(__name__)
WORKER_COUNT = 2
JOIN_SECONDS = 5.0


class GenerationWorkers:
    """One bounded cohort per supported local backend process."""

    def __init__(self, database_factory: Callable[[], DatabaseManager],
                 model_factory: Callable[[], ModelService]) -> None:
        self._database_factory = database_factory
        self._model_factory = model_factory
        self._lock = Lock()
        self._stop = Event()
        self._threads: list[Thread] = []
        self._started = False

    def start(self) -> None:
        with self._lock:
            if self._started or any(t.is_alive() for t in self._threads):
                raise RuntimeError("Generation worker cohort is already active.")
            self._stop = Event()
            self._threads = []
            for index in range(WORKER_COUNT):
                thread = Thread(target=self._run, args=(self._stop,), daemon=True,
                                name=f"generation-worker-{index + 1}")
                try:
                    thread.start()
                except Exception:
                    logger.warning("Generation worker start failed.")
                    continue
                self._threads.append(thread)
            self._started = True

    def available(self) -> bool:
        with self._lock:
            return self._started and not self._stop.is_set() and any(t.is_alive() for t in self._threads)

    def stop(self) -> None:
        with self._lock:
            self._stop.set()
            threads = tuple(self._threads)
            self._started = False
        deadline = monotonic() + JOIN_SECONDS
        for thread in threads:
            thread.join(max(0.0, deadline - monotonic()))
        if any(t.is_alive() for t in threads):
            logger.warning("Generation worker shutdown grace expired.")

    def _run(self, stopping: Event) -> None:
        database = None
        last_logged: dict[str, float] = {}
        delay = 0.5
        try:
            database = self._database_factory()
            queue = GenerationQueue(database)
            while not stopping.is_set():
                try:
                    worked = queue.run_one(stopping.is_set, self._model_factory)
                except Exception as exc:
                    category = ("commit-unconfirmed" if isinstance(exc, CommitUnconfirmed)
                                else "database-unavailable" if isinstance(exc, DatabaseUnavailableError)
                                else "database-fault" if isinstance(exc, SQLAlchemyError) else "worker-fault")
                    now = monotonic()
                    if now - last_logged.get(category, float("-inf")) >= 30:
                        logger.warning("Generation worker fault category=%s", category)
                        last_logged[category] = now
                    stopping.wait(delay)
                    delay = min(5.0, delay * 2)
                else:
                    delay = 0.5
                    if not worked:
                        stopping.wait(uniform(0.2, 0.3))
        except BaseException:
            # Do not leak unhandled thread exceptions/tracebacks or spawn replacements.
            logger.warning("Generation worker exited unexpectedly.")
        finally:
            if database is not None:
                try:
                    database.dispose()
                except Exception:
                    logger.warning("Generation worker database disposal failed.")
