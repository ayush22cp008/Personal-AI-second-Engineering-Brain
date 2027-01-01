import pytest

import app.config as config
from app.config import (
    DEFAULT_GROQ_MODEL,
    DEFAULT_MODEL_MAX_OUTPUT_TOKENS,
    DEFAULT_MODEL_REASONING_EFFORT,
    load_settings,
)


def test_load_settings_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "APP_NAME",
        "APP_ENV",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "MODEL_TIMEOUT_SECONDS",
        "MODEL_MAX_RETRIES",
        "MODEL_RETRY_AFTER_CAP_SECONDS",
        "MODEL_MAX_OUTPUT_TOKENS",
        "MODEL_REASONING_EFFORT",
        "MODEL_MAX_TOTAL_DURATION_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    # Keep this defaults test independent of a developer's local backend/.env file.
    monkeypatch.setattr(config, "load_dotenv", lambda: None)

    settings = load_settings()

    assert settings.groq_model == DEFAULT_GROQ_MODEL
    assert settings.model_max_output_tokens == DEFAULT_MODEL_MAX_OUTPUT_TOKENS == 2048
    assert settings.model_reasoning_effort == DEFAULT_MODEL_REASONING_EFFORT == "medium"
    assert settings.model_max_retries == 2
    assert settings.model_retry_after_cap_seconds == 30.0
    assert settings.model_timeout_seconds == 30.0
    assert settings.model_max_total_duration_seconds == 90.0


@pytest.mark.parametrize(
    "env_key,env_val",
    [
        ("MODEL_TIMEOUT_SECONDS", "0"),
        ("MODEL_TIMEOUT_SECONDS", "not-a-number"),
        ("MODEL_TIMEOUT_SECONDS", "nan"),
        ("MODEL_TIMEOUT_SECONDS", "inf"),
        ("MODEL_MAX_TOTAL_DURATION_SECONDS", "0"),
        ("MODEL_MAX_TOTAL_DURATION_SECONDS", "nan"),
        ("MODEL_MAX_TOTAL_DURATION_SECONDS", "inf"),
        ("MODEL_MAX_TOTAL_DURATION_SECONDS", "121"),
        ("MODEL_MAX_RETRIES", "3"),
        ("MODEL_MAX_RETRIES", "-1"),
        ("MODEL_RETRY_AFTER_CAP_SECONDS", "31"),
        ("MODEL_RETRY_AFTER_CAP_SECONDS", "nan"),
        ("MODEL_RETRY_AFTER_CAP_SECONDS", "inf"),
        ("MODEL_MAX_OUTPUT_TOKENS", "0"),
        ("MODEL_REASONING_EFFORT", "invalid"),
    ],
)
def test_load_settings_rejects_invalid_values(
    monkeypatch: pytest.MonkeyPatch, env_key: str, env_val: str
) -> None:
    monkeypatch.setattr(config, "load_dotenv", lambda: None)
    monkeypatch.setenv(env_key, env_val)

    with pytest.raises(ValueError):
        load_settings()
