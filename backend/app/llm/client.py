from typing import Protocol

from app.llm.types import ModelRequest, ModelResponse


class ModelClient(Protocol):
    """Provider-independent interface for text generation."""

    def generate(self, request: ModelRequest) -> ModelResponse:
        ...
