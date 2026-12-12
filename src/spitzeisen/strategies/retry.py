"""
Retry strategies.

A few common default strategies are provided and configured at runtime.
You can create your own RetryStrategy by implementing the RetryStrategy Protocol.
"""

import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Protocol, runtime_checkable

from httpx2 import NetworkError, Response, TimeoutException

from spitzeisen.exceptions import HTTP_SERVER_ERROR_MIN, HTTP_TOO_MANY_REQUESTS


@dataclass(frozen=True, slots=True)
class Retry:
    """Wait `delay` seconds, then send the request again. `source` names where the delay came from in logs."""

    delay: float
    source: str = "backoff"

    def __post_init__(self) -> None:
        """Reject a delay that sleep can't use, so both clients fail the same way."""
        if not self.delay >= 0:
            msg = f"Retry delay must be a number >= 0, got {self.delay}"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class GiveUp:
    """
    Stop retrying and raise. Return it for a failure that is not worth retrying at all, too.

    Set `retry_after` so the core can log it.
    """

    retry_after: float | None = None


@runtime_checkable
class RetryStrategy(Protocol):
    """
    Decides which failed attempts are retried, how long to wait, and when to give up.

    A failure is the error `Response` (status 400 or above) or the httpx2 transport exception.
    """

    def next_attempt(self, attempt: int, failure: Response | Exception) -> Retry | GiveUp:
        """
        Decide what follows a failure.

        `attempt` counts the retries already made, starting at 0 for the first request.
        """
        ...


def parse_retry_after(response: Response) -> float | None:
    """
    Read the `Retry-After` header as seconds to wait, or None when it is absent or unparseable.

    Accepts delay-seconds and an HTTP-date (RFC 9110). A negative or past value means 0.
    """
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(value).timestamp() - time.time()
        except (TypeError, ValueError):
            return None
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


class DefaultRetryStrategy:
    """
    Retry 429, 5xx, timeouts, and network errors up to `max_retries` times.

    The wait is the delay the server asks for when `server_delay` reads one from the response,
    otherwise `max(backoff_floor, 2**attempt)` seconds. A server delay above
    `max_server_delay` gives up instantly.

    `server_delay` defaults to `parse_retry_after`. Pass another reader for an API that sends
    its delay in a different header. Override `is_retryable` to change which failures are retried.
    """

    def __init__(
        self,
        max_retries: int = 3,
        *,
        backoff_floor: float = 1.0,
        max_server_delay: float = 60.0,
        server_delay: Callable[[Response], float | None] = parse_retry_after,
    ) -> None:
        """Store the retry limit, backoff, and server delay settings."""
        self.max_retries = max_retries
        self.backoff_floor = backoff_floor
        self.max_server_delay = max_server_delay
        self.server_delay = server_delay

    def is_retryable(self, failure: Response | Exception) -> bool:
        """Retry rate limiting and transient faults."""
        if isinstance(failure, Response):
            return failure.status_code == HTTP_TOO_MANY_REQUESTS or failure.status_code >= HTTP_SERVER_ERROR_MIN
        return isinstance(failure, (TimeoutException, NetworkError))

    def next_attempt(self, attempt: int, failure: Response | Exception) -> Retry | GiveUp:
        """Wait the server's delay or the backoff for a retryable failure, until the retries run out."""
        if not self.is_retryable(failure) or attempt >= self.max_retries:
            return GiveUp()
        delay = self.server_delay(failure) if isinstance(failure, Response) else None
        if delay is None:
            return Retry(max(self.backoff_floor, 2**attempt))
        if delay > self.max_server_delay:
            return GiveUp(retry_after=delay)
        return Retry(delay, source="server")
