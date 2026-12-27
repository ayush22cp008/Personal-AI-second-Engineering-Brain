from typing import Optional

from fastapi import FastAPI

from app.api.dev_routes import create_dev_router
from app.config import Settings, load_settings
from app.llm.groq_adapter import GroqModelClient
from app.llm.service import ModelService


def create_app(
    settings: Optional[Settings] = None,
    model_service: Optional[ModelService] = None,
) -> FastAPI:
    resolved_settings = settings if settings is not None else load_settings()

    fastapi_app = FastAPI(
        title=resolved_settings.app_name,
        version="0.2.0",
    )

    @fastapi_app.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    # Temporary M2 stateless integration route: strictly local development only (fails closed).
    if resolved_settings.is_development:
        def _service_factory() -> ModelService:
            if model_service is not None:
                return model_service
            client = GroqModelClient(
                api_key=resolved_settings.groq_api_key,
                max_retries=resolved_settings.model_max_retries,
                retry_after_cap_seconds=resolved_settings.model_retry_after_cap_seconds,
            )
            return ModelService(client=client, settings=resolved_settings)

        fastapi_app.include_router(create_dev_router(_service_factory))

    return fastapi_app


app = create_app()
