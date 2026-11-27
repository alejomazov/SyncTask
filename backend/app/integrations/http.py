"""Pieces shared by the clients of Google and Microsoft: errors, OAuth tokens and retries."""

import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx

# Quota limits and transient failures are retried with a growing wait (RNF10).
MAX_ATTEMPTS = 3
BASE_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 8.0
TRANSIENT_STATUSES = frozenset({500, 502, 503, 504})
# Requests that can be repeated without doing the work twice. A POST that failed with a server
# error may still have been applied, so it is retried only when it was refused for quota.
IDEMPOTENT_METHODS = frozenset({"GET", "PATCH", "PUT", "DELETE"})

logger = logging.getLogger(__name__)

# Replaced in tests to avoid real waits.
_sleep: Callable[[float], None] = time.sleep


class ProviderAPIError(Exception):
    """The provider could not be reached or returned an unexpected response."""


class ProviderAuthError(ProviderAPIError):
    """The provider rejected the credentials; the user has to authorize again."""


class ProviderNotFoundError(ProviderAPIError):
    """The requested resource does not exist in the account."""


@dataclass(frozen=True)
class TokenResponse:
    access_token: str
    expires_in: int
    scope: str
    refresh_token: str | None


def retry_delay(response: httpx.Response | None, attempt: int) -> float:
    """Wait before the next attempt: what the provider asks for, or an exponential backoff."""
    retry_after = response.headers.get("Retry-After") if response is not None else None
    if retry_after is not None and retry_after.isdigit():
        return min(float(retry_after), MAX_DELAY_SECONDS)
    backoff = BASE_DELAY_SECONDS * 2**attempt
    return min(backoff + random.uniform(0, backoff / 2), MAX_DELAY_SECONDS)


def send(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    error: type[ProviderAPIError],
    is_rate_limited: Callable[[httpx.Response], bool],
    **kwargs: Any,
) -> httpx.Response:
    """Send a request, retrying quota limits and transient failures with a growing wait.

    Network failures are raised as `error`; any response, even an error one, is returned.
    """
    idempotent = method in IDEMPOTENT_METHODS
    for attempt in range(MAX_ATTEMPTS):
        last_attempt = attempt == MAX_ATTEMPTS - 1
        try:
            response = client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            if last_attempt or not idempotent or not isinstance(exc, httpx.TransportError):
                raise error(f"Request failed: {type(exc).__name__}") from exc
            logger.warning("Request to %s failed (%s); retrying", url, type(exc).__name__)
            _sleep(retry_delay(None, attempt))
            continue

        retryable = is_rate_limited(response) or (
            idempotent and response.status_code in TRANSIENT_STATUSES
        )
        if not retryable or last_attempt:
            return response
        logger.warning("%s returned %s; retrying", url, response.status_code)
        _sleep(retry_delay(response, attempt))
    raise AssertionError("unreachable")
