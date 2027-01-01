import math
import os
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

from dotenv import load_dotenv

DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_MODEL_TIMEOUT_SECONDS = 30.0
DEFAULT_MODEL_MAX_TOTAL_DURATION_SECONDS = 90.0
MAX_TOTAL_DURATION_CEILING_SECONDS = 120.0
DEFAULT_MODEL_MAX_RETRIES = 2
DEFAULT_MODEL_RETRY_AFTER_CAP_SECONDS = 30.0
DEFAULT_MODEL_MAX_OUTPUT_TOKENS = 2048
DEFAULT_MODEL_REASONING_EFFORT = "medium"
ALLOWED_REASONING_EFFORTS = frozenset({"low", "medium", "high"})


@dataclass(frozen=True)
class Settings:
    app_name: str
    app_env: str
    groq_api_key: str = field(repr=False)
    groq_model: str = DEFAULT_GROQ_MODEL
    model_timeout_seconds: float = DEFAULT_MODEL_TIMEOUT_SECONDS
    model_max_retries: int = DEFAULT_MODEL_MAX_RETRIES
    model_retry_after_cap_seconds: float = DEFAULT_MODEL_RETRY_AFTER_CAP_SECONDS
    model_max_output_tokens: int = DEFAULT_MODEL_MAX_OUTPUT_TOKENS
    model_reasoning_effort: str = DEFAULT_MODEL_REASONING_EFFORT
    model_max_total_duration_seconds: float = DEFAULT_MODEL_MAX_TOTAL_DURATION_SECONDS
    database_url: Optional[str] = field(default=None, repr=False)
    frontend_origin: str = "http://127.0.0.1:3000"

    def __post_init__(self) -> None:
        origin = urlsplit(self.frontend_origin)
        if (
            origin.scheme != "http"
            or origin.hostname not in {"127.0.0.1", "localhost"}
            or not origin.port
            or self.frontend_origin != f"http://{origin.hostname}:{origin.port}"
        ):
            raise ValueError("FRONTEND_ORIGIN must be an exact HTTP loopback origin with a port.")
        if not self.groq_model.strip():
            raise ValueError("GROQ_MODEL must not be empty.")
        if not math.isfinite(self.model_timeout_seconds) or self.model_timeout_seconds <= 0:
            raise ValueError("MODEL_TIMEOUT_SECONDS must be a finite number greater than 0.")
        if not math.isfinite(self.model_max_total_duration_seconds) or not (
            0 < self.model_max_total_duration_seconds <= MAX_TOTAL_DURATION_CEILING_SECONDS
        ):
            raise ValueError(
                "MODEL_MAX_TOTAL_DURATION_SECONDS must be a finite number between 0 (exclusive) and 120."
            )
        if not (0 <= self.model_max_retries <= 2):
            raise ValueError("MODEL_MAX_RETRIES must be between 0 and 2.")
        if not math.isfinite(self.model_retry_after_cap_seconds) or not (
            0 <= self.model_retry_after_cap_seconds <= 30
        ):
            raise ValueError(
                "MODEL_RETRY_AFTER_CAP_SECONDS must be a finite number between 0 and 30."
            )
        if self.model_max_output_tokens < 1:
            raise ValueError("MODEL_MAX_OUTPUT_TOKENS must be at least 1.")
        if self.model_reasoning_effort not in ALLOWED_REASONING_EFFORTS:
            raise ValueError(
                "MODEL_REASONING_EFFORT must be one of: low, medium, high."
            )

    @property
    def is_development(self) -> bool:
        return self.app_env.strip().lower() == "development"


def _parse_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        raise ValueError(f"{name} must be a valid number.") from None


def _parse_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        raise ValueError(f"{name} must be a valid integer.") from None


def load_settings() -> Settings:
    load_dotenv()
    raw_effort = (
        os.getenv("MODEL_REASONING_EFFORT", DEFAULT_MODEL_REASONING_EFFORT)
        .strip()
        .lower()
    )
    return Settings(
        app_name=os.getenv("APP_NAME", "Personal AI Engineering Brain"),
        app_env=os.getenv("APP_ENV", ""),
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_model=os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip(),
        model_timeout_seconds=_parse_float(
            "MODEL_TIMEOUT_SECONDS", DEFAULT_MODEL_TIMEOUT_SECONDS
        ),
        model_max_retries=_parse_int("MODEL_MAX_RETRIES", DEFAULT_MODEL_MAX_RETRIES),
        model_retry_after_cap_seconds=_parse_float(
            "MODEL_RETRY_AFTER_CAP_SECONDS", DEFAULT_MODEL_RETRY_AFTER_CAP_SECONDS
        ),
        model_max_output_tokens=_parse_int(
            "MODEL_MAX_OUTPUT_TOKENS", DEFAULT_MODEL_MAX_OUTPUT_TOKENS
        ),
        model_reasoning_effort=raw_effort,
        model_max_total_duration_seconds=_parse_float(
            "MODEL_MAX_TOTAL_DURATION_SECONDS",
            DEFAULT_MODEL_MAX_TOTAL_DURATION_SECONDS,
        ),
        database_url=(os.getenv("DATABASE_URL") or "").strip() or None,
        frontend_origin=os.getenv("FRONTEND_ORIGIN", "http://127.0.0.1:3000"),
    )
