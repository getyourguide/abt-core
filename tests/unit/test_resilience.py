"""Unit tests for integration resilience helpers."""

from __future__ import annotations

import pytest

from abt.integrations._resilience import (
    IntegrationError,
    format_integration_error,
    integration_error_from_http_status,
    is_retryable_error,
    with_retry,
    with_retry_async,
)


def test_format_integration_error_contract() -> None:
    err = IntegrationError("boom", hint="check token", status_code=403)
    assert format_integration_error(err) == "[ERROR] boom Hint: check token (HTTP 403)"


def test_integration_error_from_http_status_retryable() -> None:
    err = integration_error_from_http_status("rate limited", 429)
    assert err.retryable is True
    assert err.status_code == 429


def test_with_retry_succeeds_after_transient() -> None:
    calls = {"n": 0}

    def fn() -> str:
        calls["n"] += 1
        if calls["n"] < 2:
            raise IntegrationError("temporary", retryable=True)
        return "ok"

    assert with_retry(fn, attempts=3) == "ok"
    assert calls["n"] == 2


def test_with_retry_does_not_retry_non_retryable() -> None:
    def fn() -> str:
        raise IntegrationError("fatal", retryable=False)

    with pytest.raises(IntegrationError):
        with_retry(fn, attempts=3)


async def test_with_retry_async_succeeds_after_transient() -> None:
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        if calls["n"] < 2:
            raise IntegrationError("temporary", retryable=True)
        return "ok"

    assert await with_retry_async(fn, attempts=3) == "ok"
    assert calls["n"] == 2


async def test_with_retry_async_does_not_retry_non_retryable() -> None:
    async def fn() -> str:
        raise IntegrationError("fatal", retryable=False)

    with pytest.raises(IntegrationError):
        await with_retry_async(fn, attempts=3)


async def test_with_retry_async_custom_predicate() -> None:
    calls = {"n": 0}

    async def fn() -> str:
        calls["n"] += 1
        if calls["n"] < 3:
            raise ValueError("transient")
        return "done"

    result = await with_retry_async(fn, attempts=5, retry_on=lambda exc: isinstance(exc, ValueError))
    assert result == "done"
    assert calls["n"] == 3


def _provider_error(name: str, status_code: int | None) -> Exception:
    """A provider-SDK-shaped error (anthropic/openai ``APIStatusError`` style) without importing the SDK."""
    cls = type(name, (Exception,), {})
    err = cls(f"{name} boom")
    if status_code is not None:
        err.status_code = status_code  # type: ignore[attr-defined]
    return err


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
        _provider_error("RateLimitError", 429),
        _provider_error("OverloadedError", 529),
        _provider_error("InternalServerError", 500),
        _provider_error("APIStatusError", 503),
        _provider_error("APITimeoutError", None),
        _provider_error("ThrottlingException", None),
        IntegrationError("slow", retryable=True),
    ],
)
def test_transient_errors_are_retryable(exc: Exception) -> None:
    assert is_retryable_error(exc) is True


def test_httpx_transport_errors_are_retryable() -> None:
    import httpx

    assert is_retryable_error(httpx.ConnectError("refused")) is True
    assert is_retryable_error(httpx.ReadTimeout("slow")) is True
    response = httpx.Response(503, request=httpx.Request("GET", "https://x"))
    assert is_retryable_error(httpx.HTTPStatusError("503", request=response.request, response=response)) is True


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("permanent"),
        ValueError("bad"),
        _provider_error("BadRequestError", 400),
        _provider_error("AuthenticationError", 401),
        _provider_error("NotFoundError", 404),
        IntegrationError("forbidden", retryable=False, status_code=403),
    ],
)
def test_deterministic_errors_are_not_retryable(exc: Exception) -> None:
    assert is_retryable_error(exc) is False


def test_retryability_walks_the_cause_chain() -> None:
    try:
        try:
            raise _provider_error("RateLimitError", 429)
        except Exception as inner:
            raise RuntimeError("workflow failed") from inner
    except RuntimeError as outer:
        assert is_retryable_error(outer) is True


def test_a_client_error_stops_the_chain_walk() -> None:
    """A 400 raised while handling a timeout is still a 400 — retrying won't fix the request."""
    try:
        try:
            raise TimeoutError("first attempt timed out")
        except TimeoutError:
            raise _provider_error("BadRequestError", 400)  # noqa: B904
    except Exception as outer:
        assert is_retryable_error(outer) is False
