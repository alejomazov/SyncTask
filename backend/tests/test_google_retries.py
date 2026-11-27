"""Retries of Google API calls on quota limits and transient failures (RNF10)."""

import httpx
import pytest

from app.integrations import http
from app.integrations.google import client as google


@pytest.fixture
def responses(monkeypatch: pytest.MonkeyPatch) -> list[httpx.Response | Exception]:
    """Responses Google gives, in order; the test appends them."""
    queue: list[httpx.Response | Exception] = []

    def handler(request: httpx.Request) -> httpx.Response:
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(google, "_transport", httpx.MockTransport(handler))
    return queue


def rate_limit_403() -> httpx.Response:
    return httpx.Response(
        403, json={"error": {"code": 403, "errors": [{"reason": "userRateLimitExceeded"}]}}
    )


def test_quota_limit_is_retried_with_a_growing_wait(
    responses: list, no_retry_waits: list[float]
) -> None:
    responses.extend([httpx.Response(429), httpx.Response(429), httpx.Response(200, json={})])

    assert google.get_event("token", "evt") == {}
    assert len(no_retry_waits) == 2
    assert no_retry_waits[1] > no_retry_waits[0]


def test_retry_after_header_is_respected(responses: list, no_retry_waits: list[float]) -> None:
    responses.extend(
        [httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200, json={})]
    )

    google.get_event("token", "evt")

    assert no_retry_waits == [3.0]


def test_rate_limit_reported_as_403_is_retried(
    responses: list, no_retry_waits: list[float]
) -> None:
    responses.extend([rate_limit_403(), httpx.Response(200, json={})])

    google.get_event("token", "evt")

    assert len(no_retry_waits) == 1


def test_other_403_is_not_retried(responses: list, no_retry_waits: list[float]) -> None:
    responses.append(httpx.Response(403, json={"error": {"errors": [{"reason": "forbidden"}]}}))

    with pytest.raises(google.GoogleError):
        google.get_event("token", "evt")
    assert no_retry_waits == []


def test_gives_up_after_three_attempts(responses: list, no_retry_waits: list[float]) -> None:
    responses.extend([httpx.Response(503)] * 3)

    with pytest.raises(google.GoogleError):
        google.get_event("token", "evt")
    assert len(no_retry_waits) == 2
    assert responses == []


def test_network_failure_of_a_read_is_retried(responses: list, no_retry_waits: list[float]) -> None:
    responses.extend([httpx.ConnectError("down"), httpx.Response(200, json={})])

    assert google.get_event("token", "evt") == {}
    assert len(no_retry_waits) == 1


def test_creating_an_event_is_not_repeated_after_a_server_error(
    responses: list, no_retry_waits: list[float]
) -> None:
    # The event may have been created before the error, so a retry could duplicate it.
    responses.append(httpx.Response(500))

    with pytest.raises(google.GoogleError):
        google.create_event("token", {"summary": "X"})
    assert no_retry_waits == []


def test_creating_an_event_is_retried_when_refused_for_quota(
    responses: list, no_retry_waits: list[float]
) -> None:
    responses.extend([httpx.Response(429), httpx.Response(200, json={"id": "e1"})])

    assert google.create_event("token", {"summary": "X"}) == {"id": "e1"}
    assert len(no_retry_waits) == 1


def test_waits_never_exceed_the_limit(responses: list, no_retry_waits: list[float]) -> None:
    responses.extend(
        [httpx.Response(429, headers={"Retry-After": "120"}), httpx.Response(200, json={})]
    )

    google.get_event("token", "evt")

    assert no_retry_waits == [http.MAX_DELAY_SECONDS]
