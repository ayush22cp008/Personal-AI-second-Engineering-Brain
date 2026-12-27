from types import SimpleNamespace
from unittest.mock import MagicMock

import groq
import httpx
import pytest

from app.llm.groq_adapter import GroqModelClient
from app.llm.types import ModelError, ModelErrorCode, ModelMessage, ModelRequest


def _request() -> ModelRequest:
    return ModelRequest(
        messages=(
            ModelMessage(role="system", content="system"),
            ModelMessage(role="user", content="hello"),
        ),
        model="openai/gpt-oss-120b",
        max_output_tokens=256,
        timeout_seconds=10.0,
    )


def _http_response(status_code: int, headers: dict[str, str] | None = None) -> httpx.Response:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    return httpx.Response(status_code=status_code, headers=headers or {}, request=req)


def _ok_completion(content: str = "ok response", finish_reason: str = "stop") -> SimpleNamespace:
    return SimpleNamespace(
        model="openai/gpt-oss-120b",
        choices=[
            SimpleNamespace(
                finish_reason=finish_reason,
                message=SimpleNamespace(content=content),
            )
        ],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def test_success_maps_content_and_usage() -> None:
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.return_value = _ok_completion("hello world")
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=lambda _: None)

    resp = adapter.generate(_request())

    assert resp.content == "hello world"
    assert resp.model == "openai/gpt-oss-120b"
    assert resp.finish_reason == "stop"
    assert resp.usage is not None
    assert resp.usage.total_tokens == 15
    assert mock_sdk.chat.completions.create.call_count == 1
    kwargs = mock_sdk.chat.completions.create.call_args.kwargs
    assert kwargs["max_completion_tokens"] == 256
    assert "max_tokens" not in kwargs
    assert kwargs["reasoning_effort"] == "medium"


def test_empty_output_raises_normalized_error() -> None:
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.return_value = _ok_completion(content="   ")
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=lambda _: None)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.EMPTY_OUTPUT
    assert mock_sdk.chat.completions.create.call_count == 1


def test_truncated_output_raises_normalized_error() -> None:
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.return_value = _ok_completion(
        content="partial", finish_reason="length"
    )
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=lambda _: None)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.TRUNCATED_OUTPUT


def test_transient_500_retries_max_two_times_and_succeeds() -> None:
    err_500 = groq.InternalServerError(
        "upstream boom", response=_http_response(500), body={"error": "secret"}
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = [err_500, err_500, _ok_completion("recovered")]
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    resp = adapter.generate(_request())

    assert resp.content == "recovered"
    assert mock_sdk.chat.completions.create.call_count == 3
    assert len(sleeps) == 2


def test_rate_limit_respects_retry_after_under_cap() -> None:
    err_429 = groq.RateLimitError(
        "slow down", response=_http_response(429, {"Retry-After": "1"}), body=None
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = [err_429, _ok_completion("ok after wait")]
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    resp = adapter.generate(_request())

    assert resp.content == "ok after wait"
    assert sleeps == [1.0]
    assert mock_sdk.chat.completions.create.call_count == 2


def test_rate_limit_over_30s_stops_without_retrying() -> None:
    err_429 = groq.RateLimitError(
        "slow down", response=_http_response(429, {"Retry-After": "45"}), body=None
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_429
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.RATE_LIMITED
    assert exc_info.value.retryable is False
    assert sleeps == []
    assert mock_sdk.chat.completions.create.call_count == 1


def test_auth_error_never_retried_and_no_secret_leak() -> None:
    err_401 = groq.AuthenticationError(
        "invalid api key gsk_super_secret_12345",
        response=_http_response(401),
        body={"raw": "gsk_super_secret_12345"},
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_401
    adapter = GroqModelClient(api_key="gsk_super_secret_12345", client=mock_sdk, sleep_fn=lambda _: None)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.AUTH_ERROR
    assert exc_info.value.retryable is False
    assert "gsk_super_secret_12345" not in exc_info.value.message
    assert mock_sdk.chat.completions.create.call_count == 1


def test_invalid_request_never_retried() -> None:
    err_400 = groq.BadRequestError(
        "bad payload", response=_http_response(400), body=None
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_400
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=lambda _: None)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.INVALID_REQUEST
    assert mock_sdk.chat.completions.create.call_count == 1


def test_timeout_retries_max_two_times_then_raises_timeout() -> None:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    err_timeout = groq.APITimeoutError(request=req)
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_timeout
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.TIMEOUT
    assert mock_sdk.chat.completions.create.call_count == 3
    assert len(sleeps) == 2


def test_connection_error_retries_exhausted() -> None:
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    err_conn = groq.APIConnectionError(request=req)
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_conn
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.TRANSIENT_FAILURE
    assert exc_info.value.retryable is True
    assert mock_sdk.chat.completions.create.call_count == 3
    assert len(sleeps) == 2


def test_rate_limit_retries_exhausted() -> None:
    err_429 = groq.RateLimitError(
        "slow down", response=_http_response(429, {"Retry-After": "1"}), body=None
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_429
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.RATE_LIMITED
    assert mock_sdk.chat.completions.create.call_count == 3
    assert sleeps == [1.0, 1.0]


def test_rate_limit_http_date_over_cap_stops_immediately() -> None:
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True)
    err_429 = groq.RateLimitError(
        "slow down", response=_http_response(429, {"Retry-After": future}), body=None
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_429
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.RATE_LIMITED
    assert exc_info.value.retryable is False
    assert sleeps == []
    assert mock_sdk.chat.completions.create.call_count == 1


@pytest.mark.parametrize(
    "exc_factory,expected_code",
    [
        (
            lambda: groq.PermissionDeniedError(
                "forbidden", response=_http_response(403), body=None
            ),
            ModelErrorCode.AUTH_ERROR,
        ),
        (
            lambda: groq.NotFoundError(
                "not found", response=_http_response(404), body=None
            ),
            ModelErrorCode.INVALID_REQUEST,
        ),
        (
            lambda: groq.UnprocessableEntityError(
                "invalid", response=_http_response(422), body=None
            ),
            ModelErrorCode.INVALID_REQUEST,
        ),
    ],
)
def test_non_retryable_provider_errors(exc_factory, expected_code: ModelErrorCode) -> None:
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = exc_factory()
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=lambda _: None)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == expected_code
    assert exc_info.value.retryable is False
    assert mock_sdk.chat.completions.create.call_count == 1


def test_5xx_respects_retry_after_under_cap() -> None:
    err_503 = groq.InternalServerError(
        "temp unavailable",
        response=_http_response(503, {"Retry-After": "2"}),
        body=None,
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = [err_503, _ok_completion("ok after 503")]
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    resp = adapter.generate(_request())

    assert resp.content == "ok after 503"
    assert sleeps == [2.0]
    assert mock_sdk.chat.completions.create.call_count == 2


def test_5xx_retry_after_over_cap_stops_immediately() -> None:
    err_503 = groq.InternalServerError(
        "temp unavailable",
        response=_http_response(503, {"Retry-After": "60"}),
        body=None,
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_503
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.TRANSIENT_FAILURE
    assert exc_info.value.retryable is False
    assert sleeps == []
    assert mock_sdk.chat.completions.create.call_count == 1


def test_5xx_http_date_retry_after_over_cap_stops_immediately() -> None:
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True)
    err_503 = groq.InternalServerError(
        "temp unavailable",
        response=_http_response(503, {"Retry-After": future}),
        body=None,
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_503
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(_request())

    assert exc_info.value.code == ModelErrorCode.TRANSIENT_FAILURE
    assert exc_info.value.retryable is False
    assert sleeps == []
    assert mock_sdk.chat.completions.create.call_count == 1


def test_5xx_http_date_retry_after_under_cap_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    import app.llm.groq_adapter as groq_adapter

    fixed_now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now.astimezone(tz)

    monkeypatch.setattr(groq_adapter, "datetime", FrozenDateTime)
    retry_at = fixed_now + timedelta(seconds=5)
    retry_after = format_datetime(retry_at, usegmt=True)
    err_503 = groq.InternalServerError(
        "temp unavailable",
        response=_http_response(503, {"Retry-After": retry_after}),
        body=None,
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = [err_503, _ok_completion("ok after http-date")]
    sleeps: list[float] = []
    adapter = GroqModelClient(api_key="gsk_secret", client=mock_sdk, sleep_fn=sleeps.append)

    resp = adapter.generate(_request())

    assert resp.content == "ok after http-date"
    assert mock_sdk.chat.completions.create.call_count == 2
    # The exact HTTP-date delay must be honored; ordinary exponential backoff is < 1 second.
    assert sleeps == [5.0]


def test_total_duration_exceeded_stops_before_sleep() -> None:
    # clock starts at 0, deadline = 3.0; after 1st attempt clock is 2.5 (remaining 0.5 < Retry-After 2.0)
    ticks = iter([0.0, 0.0, 2.5])
    err_503 = groq.InternalServerError(
        "temp unavailable",
        response=_http_response(503, {"Retry-After": "2"}),
        body=None,
    )
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.side_effect = err_503
    sleeps: list[float] = []
    adapter = GroqModelClient(
        api_key="gsk_secret",
        client=mock_sdk,
        sleep_fn=sleeps.append,
        monotonic_fn=lambda: next(ticks),
    )
    req = ModelRequest(
        messages=_request().messages,
        model="openai/gpt-oss-120b",
        max_output_tokens=256,
        timeout_seconds=10.0,
        max_total_duration_seconds=3.0,
    )

    with pytest.raises(ModelError) as exc_info:
        adapter.generate(req)

    assert exc_info.value.code == ModelErrorCode.TIMEOUT
    assert sleeps == []
    assert mock_sdk.chat.completions.create.call_count == 1


def test_total_duration_clamps_per_attempt_timeout() -> None:
    # deadline = 4.0, remaining = 4.0 < per-attempt timeout 30.0
    ticks = iter([0.0, 0.0])
    mock_sdk = MagicMock()
    mock_sdk.chat.completions.create.return_value = _ok_completion("ok")
    adapter = GroqModelClient(
        api_key="gsk_secret",
        client=mock_sdk,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: next(ticks),
    )
    req = ModelRequest(
        messages=_request().messages,
        model="openai/gpt-oss-120b",
        max_output_tokens=256,
        timeout_seconds=30.0,
        max_total_duration_seconds=4.0,
    )

    resp = adapter.generate(req)

    assert resp.content == "ok"
    assert mock_sdk.chat.completions.create.call_args.kwargs["timeout"] == 4.0
