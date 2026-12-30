import email.utils
import logging
import random
import time
from datetime import datetime, timezone
from typing import Any, Callable, Optional

import groq

from app.llm.types import (
    ModelError,
    ModelErrorCode,
    ModelRequest,
    ModelResponse,
    ModelUsage,
)

MAX_ADAPTER_RETRIES = 2
DEFAULT_RETRY_AFTER_CAP_SECONDS = 30.0
MAX_TOTAL_DURATION_CEILING_SECONDS = 120.0
BASE_BACKOFF_SECONDS = 0.5
logger = logging.getLogger(__name__)


def _parse_retry_after_seconds(exc: Exception) -> Optional[float]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    raw = headers.get("retry-after") or headers.get("Retry-After")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        retry_dt = email.utils.parsedate_to_datetime(text)
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=timezone.utc)
        delta = (retry_dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def _compute_backoff(attempt_index: int) -> float:
    base = BASE_BACKOFF_SECONDS * (2 ** attempt_index)
    jitter = random.uniform(0.0, 0.25)
    return base + jitter


class GroqModelClient:
    """Groq adapter implementing ModelClient. All Groq SDK details stay isolated here."""

    def __init__(
        self,
        api_key: str,
        *,
        max_retries: int = MAX_ADAPTER_RETRIES,
        retry_after_cap_seconds: float = DEFAULT_RETRY_AFTER_CAP_SECONDS,
        client: Optional[Any] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api_key = api_key.strip()
        self._max_retries = max(0, min(max_retries, MAX_ADAPTER_RETRIES))
        self._retry_after_cap_seconds = max(
            0.0, min(retry_after_cap_seconds, DEFAULT_RETRY_AFTER_CAP_SECONDS)
        )
        self._client = client
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn

    def _get_client(self, timeout_seconds: float) -> Any:
        if self._client is not None:
            return self._client
        if not self._api_key:
            raise ModelError(
                ModelErrorCode.CONFIGURATION_ERROR,
                "Groq API key is not configured on the server.",
                retryable=False,
                status_code=500,
            )
        # Disable SDK automatic retries so retry policy is strictly adapter-owned.
        try:
            return groq.Groq(api_key=self._api_key, timeout=timeout_seconds, max_retries=0)
        except Exception as exc:
            logger.warning("Model client initialization failed: %s", type(exc).__name__)
            raise ModelError(
                ModelErrorCode.CONFIGURATION_ERROR,
                "Model client initialization failed.",
                status_code=500,
            ) from None

    def _extract_response(self, raw_response: Any, fallback_model: str) -> ModelResponse:
        choices = getattr(raw_response, "choices", None) or []
        if not choices:
            raise ModelError(
                ModelErrorCode.EMPTY_OUTPUT,
                "Model provider returned no choices.",
                retryable=False,
                status_code=502,
            )

        choice = choices[0]
        finish_reason = getattr(choice, "finish_reason", None)
        message = getattr(choice, "message", None)
        content = getattr(message, "content", None)

        if finish_reason == "length":
            raise ModelError(
                ModelErrorCode.TRUNCATED_OUTPUT,
                "Model response was truncated because it reached the output token limit.",
                retryable=False,
                status_code=502,
            )

        if not isinstance(content, str) or not content.strip():
            raise ModelError(
                ModelErrorCode.EMPTY_OUTPUT,
                "Model provider returned empty content.",
                retryable=False,
                status_code=502,
            )

        usage_obj = getattr(raw_response, "usage", None)
        usage = None
        if usage_obj is not None:
            usage = ModelUsage(
                prompt_tokens=getattr(usage_obj, "prompt_tokens", None),
                completion_tokens=getattr(usage_obj, "completion_tokens", None),
                total_tokens=getattr(usage_obj, "total_tokens", None),
            )

        return ModelResponse(
            content=content,
            model=getattr(raw_response, "model", None) or fallback_model,
            finish_reason=finish_reason,
            usage=usage,
        )

    def _sleep_within_budget(self, wait_seconds: float, deadline: float) -> None:
        remaining = deadline - self._monotonic_fn()
        if remaining <= 0 or wait_seconds >= remaining:
            raise ModelError(
                ModelErrorCode.TIMEOUT,
                "Model provider request exceeded maximum total duration.",
                retryable=True,
                status_code=504,
            )
        self._sleep_fn(wait_seconds)

    def generate(self, request: ModelRequest) -> ModelResponse:
        client = self._get_client(request.timeout_seconds)
        payload_messages = [
            {"role": msg.role, "content": msg.content} for msg in request.messages
        ]

        bounded_total = min(
            max(0.0, request.max_total_duration_seconds),
            MAX_TOTAL_DURATION_CEILING_SECONDS,
        )
        deadline = self._monotonic_fn() + bounded_total

        total_attempts = 1 + self._max_retries
        for attempt in range(total_attempts):
            remaining = deadline - self._monotonic_fn()
            if remaining <= 0:
                raise ModelError(
                    ModelErrorCode.TIMEOUT,
                    "Model provider request exceeded maximum total duration.",
                    retryable=True,
                    status_code=504,
                )
            attempt_timeout = min(request.timeout_seconds, remaining)
            try:
                raw = client.chat.completions.create(
                    model=request.model,
                    messages=payload_messages,
                    max_completion_tokens=request.max_output_tokens,
                    reasoning_effort=request.reasoning_effort,
                    timeout=attempt_timeout,
                )
                return self._extract_response(raw, fallback_model=request.model)

            except ModelError:
                raise

            except (groq.AuthenticationError, groq.PermissionDeniedError) as exc:
                raise ModelError(
                    ModelErrorCode.AUTH_ERROR,
                    "Model provider authentication failed.",
                    retryable=False,
                    status_code=getattr(exc, "status_code", 401),
                ) from exc

            except (
                groq.BadRequestError,
                groq.NotFoundError,
                groq.UnprocessableEntityError,
            ) as exc:
                raise ModelError(
                    ModelErrorCode.INVALID_REQUEST,
                    "Model provider rejected the request as invalid.",
                    retryable=False,
                    status_code=getattr(exc, "status_code", 400),
                ) from exc

            except groq.APITimeoutError as exc:
                if attempt < self._max_retries:
                    self._sleep_within_budget(_compute_backoff(attempt), deadline)
                    continue
                raise ModelError(
                    ModelErrorCode.TIMEOUT,
                    "Model provider request timed out.",
                    retryable=True,
                    status_code=504,
                ) from exc

            except groq.RateLimitError as exc:
                retry_after = _parse_retry_after_seconds(exc)
                if retry_after is not None and retry_after > self._retry_after_cap_seconds:
                    raise ModelError(
                        ModelErrorCode.RATE_LIMITED,
                        "Model provider rate limit requires waiting longer than 30 seconds.",
                        retryable=False,
                        status_code=429,
                    ) from exc
                if attempt < self._max_retries:
                    wait_seconds = (
                        retry_after if retry_after is not None else _compute_backoff(attempt)
                    )
                    self._sleep_within_budget(wait_seconds, deadline)
                    continue
                raise ModelError(
                    ModelErrorCode.RATE_LIMITED,
                    "Model provider rate limit exceeded after retries.",
                    retryable=True,
                    status_code=429,
                ) from exc

            except groq.APIConnectionError as exc:
                if attempt < self._max_retries:
                    self._sleep_within_budget(_compute_backoff(attempt), deadline)
                    continue
                raise ModelError(
                    ModelErrorCode.TRANSIENT_FAILURE,
                    "Unable to reach model provider after retries.",
                    retryable=True,
                    status_code=503,
                ) from exc

            except groq.APIStatusError as exc:
                status = getattr(exc, "status_code", 500)
                if 500 <= status < 600:
                    retry_after = _parse_retry_after_seconds(exc)
                    if retry_after is not None and retry_after > self._retry_after_cap_seconds:
                        raise ModelError(
                            ModelErrorCode.TRANSIENT_FAILURE,
                            "Model provider server error requires waiting longer than 30 seconds.",
                            retryable=False,
                            status_code=status,
                        ) from exc
                    if attempt < self._max_retries:
                        wait_seconds = (
                            retry_after if retry_after is not None else _compute_backoff(attempt)
                        )
                        self._sleep_within_budget(wait_seconds, deadline)
                        continue
                    raise ModelError(
                        ModelErrorCode.TRANSIENT_FAILURE,
                        "Model provider returned a temporary server error.",
                        retryable=True,
                        status_code=status,
                    ) from exc
                raise ModelError(
                    ModelErrorCode.PROVIDER_ERROR,
                    "Model provider returned an error.",
                    retryable=False,
                    status_code=status,
                ) from exc

            except Exception as exc:
                logger.warning("Unexpected model provider failure: %s", type(exc).__name__)
                raise ModelError(
                    ModelErrorCode.PROVIDER_ERROR,
                    "Unexpected error while communicating with model provider.",
                    retryable=False,
                    status_code=502,
                ) from None

        raise ModelError(
            ModelErrorCode.TRANSIENT_FAILURE,
            "Model request exhausted all retry attempts.",
            retryable=True,
            status_code=503,
        )
