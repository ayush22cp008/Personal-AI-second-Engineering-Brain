from dataclasses import dataclass
from enum import Enum
from typing import Literal, Optional

MessageRole = Literal["system", "user", "assistant"]
ReasoningEffort = Literal["low", "medium", "high"]


class ModelErrorCode(str, Enum):
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"
    AUTH_ERROR = "AUTH_ERROR"
    INVALID_REQUEST = "INVALID_REQUEST"
    RATE_LIMITED = "RATE_LIMITED"
    TIMEOUT = "TIMEOUT"
    TRANSIENT_FAILURE = "TRANSIENT_FAILURE"
    EMPTY_OUTPUT = "EMPTY_OUTPUT"
    TRUNCATED_OUTPUT = "TRUNCATED_OUTPUT"
    PROVIDER_ERROR = "PROVIDER_ERROR"


class ModelError(Exception):
    """Provider-independent, safe normalized error raised by ModelClient implementations."""

    def __init__(
        self,
        code: ModelErrorCode,
        message: str,
        *,
        retryable: bool = False,
        status_code: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.status_code = status_code


@dataclass(frozen=True)
class ModelMessage:
    role: MessageRole
    content: str


@dataclass(frozen=True)
class ModelRequest:
    messages: tuple[ModelMessage, ...]
    model: str
    max_output_tokens: int = 2048
    timeout_seconds: float = 30.0
    max_total_duration_seconds: float = 90.0
    reasoning_effort: ReasoningEffort = "medium"


@dataclass(frozen=True)
class ModelUsage:
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None
    total_tokens: Optional[int] = None


@dataclass(frozen=True)
class ModelResponse:
    content: str
    model: str
    finish_reason: Optional[str] = None
    usage: Optional[ModelUsage] = None
