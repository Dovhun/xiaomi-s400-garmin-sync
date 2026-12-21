"""Resilient HTTP helpers with explicit timeouts and safe retry rules."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar

import requests

logger = logging.getLogger(__name__)
T = TypeVar("T")

DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
DEFAULT_READ_TIMEOUT_SECONDS = 30.0
DEFAULT_HTTP_TIMEOUT: tuple[float, float] = (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_READ_TIMEOUT_SECONDS,
)

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF_BASE_SECONDS = 1.0

NO_RETRY_STATUS_CODES: frozenset[int] = frozenset({401, 403, 429})


class NonRetryableHTTPError(RuntimeError):
    """Raised on HTTP errors that must never be retried (e.g., 401/403/429)."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def is_retryable_status(status_code: int) -> bool:
    """Return True strictly for transient server errors (5xx), never 401/403/429."""
    if status_code in NO_RETRY_STATUS_CODES:
        return False
    return 500 <= status_code < 600


def extract_http_status(exc: BaseException) -> int | None:
    """Extract an HTTP status code from a requests or HTTP client exception if present."""
    for candidate in (exc, getattr(exc, "error", None), getattr(exc, "__cause__", None)):
        if candidate is None:
            continue
        response = getattr(candidate, "response", None)
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int):
            return status_code
        direct_status = getattr(candidate, "status_code", None)
        if isinstance(direct_status, int):
            return direct_status
    return None


def request_with_retry(
    session: requests.Session,
    method: str,
    url: str,
    *,
    timeout: tuple[float, float] = DEFAULT_HTTP_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
    **kwargs: Any,
) -> requests.Response:
    """Execute an HTTP request with bounded exponential backoff on network/5xx errors.

    Never retries HTTP 401, 403, 429, or any 4xx status code to avoid triggering
    account lockouts.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            response = session.request(method, url, timeout=timeout, **kwargs)
        except requests.RequestException as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
            delay = backoff_base_seconds * (2 ** (attempt - 1))
            logger.warning(
                "Transient network error on %s (attempt %d/%d); retrying in %.1fs",
                method,
                attempt,
                max_attempts,
                delay,
            )
            sleep_fn(delay)
            continue

        if response.status_code in NO_RETRY_STATUS_CODES:
            raise NonRetryableHTTPError(
                response.status_code,
                f"Non-retryable HTTP {response.status_code} response",
            )

        if is_retryable_status(response.status_code):
            if attempt >= max_attempts:
                response.raise_for_status()
            delay = backoff_base_seconds * (2 ** (attempt - 1))
            logger.warning(
                "Transient HTTP %d on %s (attempt %d/%d); retrying in %.1fs",
                response.status_code,
                method,
                attempt,
                max_attempts,
                delay,
            )
            sleep_fn(delay)
            continue

        return response

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Unreachable retry loop exit")


def call_with_retry(
    operation: Callable[[], T],
    *,
    operation_name: str,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Run a callable (e.g., Garmin API call) retrying only transient network/5xx errors.

    Never retries 401, 403, 429, or other 4xx responses.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")

    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except Exception as exc:
            status_code = extract_http_status(exc)
            if status_code is not None:
                if status_code in NO_RETRY_STATUS_CODES or not is_retryable_status(status_code):
                    raise
            elif not isinstance(exc, (requests.RequestException, TimeoutError, ConnectionError)):
                raise

            if attempt >= max_attempts:
                raise

            delay = backoff_base_seconds * (2 ** (attempt - 1))
            logger.warning(
                "Transient error during %s (status=%s, attempt %d/%d); retrying in %.1fs",
                operation_name,
                status_code if status_code is not None else "network",
                attempt,
                max_attempts,
                delay,
            )
            sleep_fn(delay)

    raise AssertionError("Unreachable retry loop exit")
