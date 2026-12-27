import os
from dataclasses import dataclass

from dotenv import load_dotenv

DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"


@dataclass(frozen=True)
class Settings:
    app_name: str
    app_env: str
    groq_api_key: str
    groq_model: str
    model_timeout_seconds: float
    model_max_retries: int
    model_retry_after_cap_seconds: float
    model_max_output_tokens: int

    @property
    def is_development(self) -> bool:
        return self.app_env.strip().lower() == "development"


def load_settings() -> Settings:
    load_dotenv()
    raw_env = os.getenv("APP_ENV", "")
    raw_timeout = float(os.getenv("MODEL_TIMEOUT_SECONDS", "30"))
    raw_retries = int(os.getenv("MODEL_MAX_RETRIES", "2"))
    raw_cap = float(os.getenv("MODEL_RETRY_AFTER_CAP_SECONDS", "30"))
    raw_max_tokens = int(os.getenv("MODEL_MAX_OUTPUT_TOKENS", "1024"))

    return Settings(
        app_name=os.getenv("APP_NAME", "Personal AI Engineering Brain"),
        app_env=raw_env,
        groq_api_key=os.getenv("GROQ_API_KEY", "").strip(),
        groq_model=os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL,
        model_timeout_seconds=max(1.0, raw_timeout),
        model_max_retries=max(0, min(raw_retries, 2)),
        model_retry_after_cap_seconds=max(0.0, min(raw_cap, 30.0)),
        model_max_output_tokens=max(1, raw_max_tokens),
    )
