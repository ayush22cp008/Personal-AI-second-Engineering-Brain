"""Real two-worker integration probe using only explicit synthetic providers."""
from threading import Event, Lock, current_thread
from time import monotonic, sleep
from uuid import uuid4

from app.config import Settings
from app.db.session import DatabaseManager
from app.llm.service import ModelService
from app.llm.types import ModelError, ModelErrorCode
from app.services.chat import ChatService
from app.services.generation_queue import GenerationQueue
from app.services.generation_workers import GenerationWorkers
from tests.test_chat import FakeModelClient, chat_rows
from tests.test_chat_retry import add_conversation, claim


def test_real_workers_orphan_independence_resource_release_and_restart(isolated_database):
    url, engine, owned = isolated_database
    ids = [add_conversation(engine, owned) for _ in range(5)]
    api = DatabaseManager(url)
    service, q = ChatService(api, lambda: True), GenerationQueue(api)
    settings = Settings(app_name="Synthetic workers", app_env="production", groq_api_key="", database_url=url)
    entered, release = Event(), Event()
    lock = Lock()
    managers, observations, violations = {}, [], []

    def manager_factory():
        manager = DatabaseManager(url, worker=True)
        with lock:
            managers[current_thread().name] = manager
        return manager

    def model_factory():
        # Per-attempt fake; callback records evidence instead of relying on an
        # assertion raised in a worker thread (which could be normalized).
        def observe():
            name = current_thread().name
            with lock:
                manager = managers[name]
                observations.append((name, manager.get_engine().pool.checkedout()))
                if len(observations) == 2:
                    entered.set()
            if not release.wait(10):
                with lock:
                    violations.append("fake release deadline")
        class SyntheticClient(FakeModelClient):
            def generate(self, request):
                result = super().generate(request)
                if request.messages[-1].content == "failure head":
                    raise ModelError(ModelErrorCode.TIMEOUT, "synthetic-private", retryable=True)
                return result
        return ModelService(SyntheticClient(observe), settings)

    cohort = GenerationWorkers(manager_factory, model_factory)
    owned.worker_cohorts.append(cohort)
    try:
        # Two recorded owners, no corresponding live threads. A second pending
        # message in each orphaned conversation must not jump its owner.
        for cid in ids[:2]:
            service.send(cid, "orphan", uuid4())
            assert claim(q).conversation_id == cid
            service.send(cid, "blocked follower", uuid4())
        for cid in ids[2:]:
            service.send(cid, "failure head" if cid == ids[2] else "eligible", uuid4())
        service.send(ids[2], "automatic follower", uuid4())
        cohort.start()
        try:
            assert entered.wait(8)
            with lock:
                assert len(observations) == 2
                assert len({name for name, _ in observations}) == 2
                assert all(checkedout == 0 for _, checkedout in observations)
                assert len({id(manager) for manager in managers.values()}) == 2
            assert cohort.available()
            assert sum(r.status == "PROCESSING" for cid in ids[2:] for r in chat_rows(engine, cid)) == 2
            assert sum(r.status == "PENDING" for cid in ids[2:] for r in chat_rows(engine, cid)) == 2
            for cid in ids[:2]:
                assert sorted(r.status for r in chat_rows(engine, cid)) == ["PENDING", "PROCESSING"]
        finally:
            # Release before stop, even on assertion failure.
            release.set()
        deadline = monotonic() + 10
        while monotonic() < deadline:
            if sum(r.role == "assistant" for cid in ids[2:] for r in chat_rows(engine, cid)) == 3:
                break
            sleep(0.025)
        assert sum(r.role == "assistant" for cid in ids[2:] for r in chat_rows(engine, cid)) == 3
        head, follower = sorted((r for r in chat_rows(engine, ids[2]) if r.role == "user"),
                                key=lambda r: r.generation_sequence)
        assert head.status == "FAILED" and head.failure_code == "TIMEOUT" and follower.status == "COMPLETED"
        cohort.stop()
        assert not any(t.is_alive() for t in cohort._threads)
        with lock:
            assert not violations and len(observations) == 4
            assert all(checkedout == 0 for _, checkedout in observations)
            assert all(manager._engine is None for manager in managers.values())
        # Restart with a newly persisted eligible head, without releasing, resetting
        # or auto-recovering either orphan. This exercises the actual cohort facility.
        service.send(ids[4], "restart work", uuid4())
        cohort.start()
        deadline = monotonic() + 10
        while monotonic() < deadline:
            if sum(r.role == "assistant" for cid in ids[2:] for r in chat_rows(engine, cid)) == 4:
                break
            sleep(0.025)
        assert sum(r.role == "assistant" for cid in ids[2:] for r in chat_rows(engine, cid)) == 4
        for cid in ids[:2]:
            assert sorted(r.status for r in chat_rows(engine, cid)) == ["PENDING", "PROCESSING"]
    finally:
        release.set()
        cohort.stop()
        api.dispose()
        assert not any(t.is_alive() for t in cohort._threads)
