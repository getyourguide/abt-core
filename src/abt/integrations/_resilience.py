"""Shared integration resilience — errors, retries, timeouts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TypeVar

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential
from tenacity.asyncio import AsyncRetrying

T = TypeVar("T")


class IntegrationError(Exception):
    """Structured integration failure for agent-facing ``[ERROR]`` responses."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        hint: str | None = None,
        status_code: int | None = None,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.hint = hint
        self.status_code = status_code
        self.__cause__ = cause


def format_integration_error(exc: BaseException) -> str:
    """Format any exception as the unified ``[ERROR]`` contract."""
    if isinstance(exc, IntegrationError):
        msg = str(exc)
        if exc.hint:
            msg = f"{msg} Hint: {exc.hint}"
        if exc.status_code is not None:
            msg = f"{msg} (HTTP {exc.status_code})"
        return f"[ERROR] {msg}"
    text = str(exc).strip() or exc.__class__.__name__
    return f"[ERROR] {text}"


def integration_error_from_http_status(
    message: str,
    status_code: int | None,
    *,
    hint: str | None = None,
) -> IntegrationError:
    retryable = status_code in (429, 500, 502, 503, 504) if status_code is not None else False
    if status_code == 403 and hint is None:
        hint = "Check credentials and resource permissions."
    if status_code == 429 and hint is None:
        hint = "Rate limited — retry after a short delay."
    if status_code in (408, 504) and hint is None:
        hint = "Request timed out — retry or increase ABT_*_REQUEST_TIMEOUT."
    return IntegrationError(message, retryable=retryable, hint=hint, status_code=status_code)


def _default_retry_predicate(exc: BaseException) -> bool:
    return isinstance(exc, IntegrationError) and exc.retryable


#: HTTP statuses worth a re-run: timeouts, too-early, rate limits, 5xx and Anthropic's 529 overload.
_TRANSIENT_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504, 529})
#: Exception class names (anywhere in the MRO) that mark a transient transport/provider failure,
#: matched by name so provider SDKs (openai, anthropic, httpx, botocore, ...) need not be imported.
_TRANSIENT_CLASS_NAMES = frozenset({"TransportError", "TimeoutException", "ConnectionError", "ConnectError"})
_TRANSIENT_NAME_HINTS = ("ratelimit", "timeout", "overloaded", "serviceunavailable", "internalserver", "throttl")


def _status_code(exc: BaseException) -> int | None:
    for holder in (exc, getattr(exc, "response", None)):
        code = getattr(holder, "status_code", None)
        if isinstance(code, int):
            return code
    return None


def _transient_verdict(exc: BaseException) -> bool | None:
    """True/False when *exc* itself decides retryability; None to keep walking its cause chain."""
    if isinstance(exc, IntegrationError):
        return True if exc.retryable else None
    code = _status_code(exc)
    if code is not None:
        return code in _TRANSIENT_STATUS_CODES  # a 4xx (bad request, auth, ...) never heals on retry
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    names = [cls.__name__ for cls in type(exc).__mro__]
    if any(n in _TRANSIENT_CLASS_NAMES or any(h in n.lower() for h in _TRANSIENT_NAME_HINTS) for n in names):
        return True
    return None


def is_retryable_error(exc: BaseException) -> bool:
    """True when *exc*, or anything in its cause/context chain, is a transient failure.

    Transient: a retryable :class:`IntegrationError`, a timeout/connection error (builtin or
    httpx-style transport error), or a provider error carrying a transient HTTP status (408,
    425, 429, 5xx, 529) or a rate-limit/overload class name. A link with a non-transient HTTP
    status (400, 401, 404, ...) stops the walk: a workflow error is usually deterministic, and
    re-running it only repeats its side effects.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        verdict = _transient_verdict(current)
        if verdict is not None:
            return verdict
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False


def with_retry(
    fn: Callable[[], T],
    *,
    attempts: int = 3,
    base_delay_seconds: float = 0.25,
    retry_on: Callable[[Exception], bool] | None = None,
) -> T:
    """Sync retry helper for SDK calls (backed by tenacity)."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    predicate = retry_on or _default_retry_predicate
    retrying = retry(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(
            multiplier=base_delay_seconds, min=base_delay_seconds, max=base_delay_seconds * (2 ** (attempts - 1))
        ),
        retry=retry_if_exception(predicate),
        reraise=True,
    )
    return retrying(fn)()


async def with_retry_async(
    fn: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay_seconds: float = 0.25,
    retry_on: Callable[[Exception], bool] | None = None,
) -> T:
    """Async retry helper for SDK calls (backed by tenacity)."""
    if attempts < 1:
        raise ValueError("attempts must be >= 1")
    predicate = retry_on or _default_retry_predicate
    async for attempt in AsyncRetrying(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(
            multiplier=base_delay_seconds, min=base_delay_seconds, max=base_delay_seconds * (2 ** (attempts - 1))
        ),
        retry=retry_if_exception(predicate),
        reraise=True,
    ):
        with attempt:
            return await fn()
    raise RuntimeError("unreachable")


__all__ = [
    "IntegrationError",
    "format_integration_error",
    "integration_error_from_http_status",
    "is_retryable_error",
    "with_retry",
    "with_retry_async",
]
