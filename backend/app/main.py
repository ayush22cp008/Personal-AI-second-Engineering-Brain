from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI

from app.api.chat_routes import create_chat_router
from app.api.conversation_errors import register_conversation_errors
from app.api.conversation_routes import create_conversation_router
from app.api.dev_routes import create_dev_router
from app.config import Settings, load_settings
from app.db.session import DatabaseManager
from app.llm.groq_adapter import GroqModelClient
from app.llm.service import ModelService
from app.services.chat import ChatService
from app.services.conversations import ConversationService


def create_app(
    settings: Optional[Settings] = None,
    model_service: Optional[ModelService] = None,
) -> FastAPI:
    resolved_settings = settings if settings is not None else load_settings()

    database = DatabaseManager(resolved_settings.database_url)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            yield
        finally:
            database.dispose()

    fastapi_app = FastAPI(
        title=resolved_settings.app_name,
        version="0.2.0",
        lifespan=lifespan,
    )
    fastapi_app.state.database = database
    register_conversation_errors(fastapi_app)
    fastapi_app.include_router(create_conversation_router(ConversationService(database)))

    @fastapi_app.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    def service_factory() -> ModelService:
        if model_service is not None:
            return model_service
        client = GroqModelClient(
            api_key=resolved_settings.groq_api_key,
            max_retries=resolved_settings.model_max_retries,
            retry_after_cap_seconds=resolved_settings.model_retry_after_cap_seconds,
        )
        return ModelService(client=client, settings=resolved_settings)

    fastapi_app.include_router(create_chat_router(ChatService(database, service_factory)))

    # Temporary M2 stateless integration route: strictly local development only (fails closed).
    if resolved_settings.is_development:
        fastapi_app.include_router(create_dev_router(service_factory))

    return fastapi_app


app = create_app()
