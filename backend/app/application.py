import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from starlette.middleware.cors import CORSMiddleware

from app.api.chat_routes import create_chat_router
from app.api.conversation_errors import register_conversation_errors
from app.api.conversation_routes import create_conversation_router
from app.api.dev_routes import create_dev_router
from app.api.hosted_access import HostedAccessMiddleware
from app.api.local_browser import LocalHostMiddleware, UnsafeBrowserRequestMiddleware
from app.config import Settings, load_settings
from app.db.session import DatabaseManager
from app.llm.groq_adapter import GroqModelClient
from app.llm.service import ModelService
from app.services.chat import ChatService
from app.services.conversations import ConversationService
from app.services.generation_workers import GenerationWorkers


def create_app(
    settings: Optional[Settings] = None,
    model_service: Optional[ModelService] = None,
    *,
    test_workers=None,
    test_model_factory: Callable[[], ModelService] | None = None,
) -> FastAPI:
    resolved_settings = settings if settings is not None else load_settings()
    if test_workers is not None and (settings is None or (model_service is None and test_model_factory is None)):
        raise ValueError("Test worker injection requires explicit settings and a fake model.")
    if test_model_factory is not None and settings is None:
        raise ValueError("Test model injection requires explicit settings.")

    database = DatabaseManager(resolved_settings.database_url)

    def service_factory() -> ModelService:
        if test_model_factory is not None:
            return test_model_factory()
        if model_service is not None:
            # Existing explicit test-only shared fake controller.
            return model_service
        client = GroqModelClient(
            api_key=resolved_settings.groq_api_key,
            max_retries=resolved_settings.model_max_retries,
            retry_after_cap_seconds=resolved_settings.model_retry_after_cap_seconds,
        )
        return ModelService(client=client, settings=resolved_settings)

    workers = test_workers if test_workers is not None else GenerationWorkers(
        lambda: DatabaseManager(resolved_settings.database_url, worker=True), service_factory,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        workers.start()
        try:
            yield
        finally:
            try:
                await asyncio.to_thread(workers.stop)
            finally:
                database.dispose()

    fastapi_app = FastAPI(
        title=resolved_settings.app_name, version="0.2.0", lifespan=lifespan,
        **({"openapi_url": None, "docs_url": None, "redoc_url": None} if resolved_settings.is_hosted else {}),
    )
    if resolved_settings.is_hosted:
        fastapi_app.add_middleware(
            HostedAccessMiddleware,
            authority=resolved_settings.hosted_api_authority,
            frontend_origin=resolved_settings.frontend_origin,
            gateway_token=resolved_settings.hosted_gateway_token,
        )
    else:
        fastapi_app.add_middleware(
            UnsafeBrowserRequestMiddleware, frontend_origin=resolved_settings.frontend_origin
        )
        fastapi_app.add_middleware(
            CORSMiddleware,
            allow_origins=[resolved_settings.frontend_origin],
            allow_methods=["GET", "POST"],
            allow_headers=["Content-Type"],
        )
        fastapi_app.add_middleware(LocalHostMiddleware)
    fastapi_app.state.database = database
    fastapi_app.state.workers = workers
    register_conversation_errors(fastapi_app)
    fastapi_app.include_router(create_conversation_router(ConversationService(database)))

    @fastapi_app.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    fastapi_app.include_router(create_chat_router(ChatService(database, workers.available)))
    if resolved_settings.is_development:
        fastapi_app.include_router(create_dev_router(service_factory))
    return fastapi_app
