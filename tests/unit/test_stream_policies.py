"""Unit tests for abt.core.components.policies."""

from __future__ import annotations

import httpx

from abt.core.components.policies import default_retryable_llm_stream_exception


def test_overload_status_code_is_retryable() -> None:
    exc = Exception("Overloaded")
    exc.status_code = 529
    assert default_retryable_llm_stream_exception(exc) is True


def test_rate_limit_status_code_is_retryable() -> None:
    exc = Exception("rate limited")
    exc.status_code = 429
    assert default_retryable_llm_stream_exception(exc) is True


def test_server_error_status_code_is_retryable() -> None:
    exc = Exception("internal error")
    exc.status_code = 503
    assert default_retryable_llm_stream_exception(exc) is True


def test_client_error_status_code_is_not_retryable() -> None:
    exc = Exception("not found")
    exc.status_code = 404
    assert default_retryable_llm_stream_exception(exc) is False


def test_connection_error_is_retryable() -> None:
    assert default_retryable_llm_stream_exception(ConnectionError("boom")) is True


def test_plain_exception_without_status_is_not_retryable() -> None:
    assert default_retryable_llm_stream_exception(RuntimeError("boom")) is False


def test_httpx_status_error_502_on_response_is_retryable() -> None:
    """httpx.HTTPStatusError (and requests.HTTPError) carry status on .response, not directly."""
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(502, request=request)
    exc = httpx.HTTPStatusError("Bad Gateway", request=request, response=response)
    assert default_retryable_llm_stream_exception(exc) is True


def test_httpx_status_error_400_on_response_is_not_retryable() -> None:
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(400, request=request)
    exc = httpx.HTTPStatusError("Bad Request", request=request, response=response)
    assert default_retryable_llm_stream_exception(exc) is False
