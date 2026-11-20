"""Unit tests for MCP error classification and root-cause extraction."""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from abt.mcps.error_policy import (
    extract_root_cause,
    is_auth_or_hard_client_error,
    is_retryable_mcp_error,
    log_retry_before_sleep,
)


class TestExtractRootCause:
    def test_plain_exception_returns_itself(self) -> None:
        exc = ValueError("boom")
        assert extract_root_cause(exc) is exc

    def test_follows_cause_chain(self) -> None:
        root = ValueError("root cause")
        try:
            try:
                raise root
            except ValueError as e:
                raise RuntimeError("wrapper") from e
        except RuntimeError as wrapper:
            assert extract_root_cause(wrapper) is root

    def test_follows_context_chain_when_not_suppressed(self) -> None:
        root = ValueError("root cause")
        try:
            try:
                raise root
            except ValueError:
                raise RuntimeError("implicit wrapper")  # noqa: B904 -- testing the implicit __context__ path
        except RuntimeError as wrapper:
            # __context__ is set implicitly by the bare `raise` inside the `except` block above.
            assert wrapper.__context__ is root
            assert extract_root_cause(wrapper) is root

    def test_suppressed_context_is_not_followed(self) -> None:
        root = ValueError("root cause")
        try:
            try:
                raise root
            except ValueError:
                raise RuntimeError("explicit suppression") from None
        except RuntimeError as wrapper:
            assert wrapper.__suppress_context__ is True
            assert extract_root_cause(wrapper) is wrapper

    def test_unwraps_exception_group_to_last_sub_exception(self) -> None:
        inner_first = ValueError("first")
        inner_last = RuntimeError("last")
        group = ExceptionGroup("group", [inner_first, inner_last])
        assert extract_root_cause(group) is inner_last

    def test_unwraps_nested_exception_groups(self) -> None:
        deepest = ValueError("deepest")
        inner_group = ExceptionGroup("inner", [deepest])
        outer_group = ExceptionGroup("outer", [inner_group])
        assert extract_root_cause(outer_group) is deepest

    def test_skips_taskgroup_teardown_noise_for_real_cause(self) -> None:
        """Regression: anyio TaskGroup cleanup can append a trailing
        'no running event loop' RuntimeError after the real connection
        failure — that noise must not win over the actual root cause."""
        request = httpx.Request("GET", "https://example.com")
        real_cause = httpx.HTTPStatusError(
            "401 unauthorized",
            request=request,
            response=httpx.Response(401, request=request),
        )
        noise = RuntimeError("no running event loop")
        group = ExceptionGroup("group", [real_cause, noise])
        assert extract_root_cause(group) is real_cause

    def test_all_noise_falls_back_to_last(self) -> None:
        a = asyncio.CancelledError()
        b = RuntimeError("no running event loop")
        group = BaseExceptionGroup("group", [a, b])
        assert extract_root_cause(group) is b

    def test_skips_noise_deeper_in_the_context_chain(self) -> None:
        """Regression (production repro): a single group member whose own
        __context__ chain bottoms out in TaskGroup teardown noise below the
        real error must still surface the real error, not the noise."""
        request = httpx.Request("GET", "https://example.com")
        real_cause = httpx.HTTPStatusError(
            "403 forbidden",
            request=request,
            response=httpx.Response(403, request=request),
        )
        try:
            try:
                raise RuntimeError("no running event loop")
            except RuntimeError:
                raise real_cause  # noqa: B904 -- mirrors the implicit __context__ chain observed in prod
        except httpx.HTTPStatusError as e:
            assert e.__context__ is not None
            group = ExceptionGroup("unhandled errors in a TaskGroup", [e])
            assert extract_root_cause(group) is real_cause

    def test_unwraps_exception_group_reached_via_cause(self) -> None:
        """An ExceptionGroup can arrive via __cause__/__context__ (not just as
        a group member) — it must still be flattened, not returned as-is."""
        deepest = ValueError("deepest")
        inner_group = ExceptionGroup("inner", [deepest])
        try:
            raise RuntimeError("wrapper") from inner_group
        except RuntimeError as wrapper:
            assert extract_root_cause(wrapper) is deepest

    def test_cyclic_context_does_not_infinite_loop(self) -> None:
        a = ValueError("a")
        b = RuntimeError("b")
        a.__context__ = b
        b.__context__ = a
        # Must terminate (raises no RecursionError / doesn't hang) and return *something* in the cycle.
        result = extract_root_cause(a)
        assert result in (a, b)


class TestIsAuthOrHardClientError:
    def test_response_status_401_is_auth_error(self) -> None:
        exc = SimpleNamespace(response=SimpleNamespace(status_code=401))
        auth_err, hard_client_err = is_auth_or_hard_client_error(exc)  # type: ignore[arg-type]
        assert (auth_err, hard_client_err) == (True, False)

    def test_response_status_400_is_hard_client_error(self) -> None:
        exc = SimpleNamespace(response=SimpleNamespace(status_code=400))
        auth_err, hard_client_err = is_auth_or_hard_client_error(exc)  # type: ignore[arg-type]
        assert (auth_err, hard_client_err) == (False, True)

    def test_httpx_status_error_401(self) -> None:
        request = httpx.Request("GET", "https://example.com")
        response = httpx.Response(401, request=request)
        exc = httpx.HTTPStatusError("unauthorized", request=request, response=response)
        assert is_auth_or_hard_client_error(exc) == (True, False)

    def test_string_fallback_detects_auth_keywords(self) -> None:
        assert is_auth_or_hard_client_error(RuntimeError("403 forbidden")) == (True, False)

    def test_string_fallback_detects_bad_request_keywords(self) -> None:
        assert is_auth_or_hard_client_error(RuntimeError("422 validation error")) == (False, True)

    def test_unrelated_error_is_neither(self) -> None:
        assert is_auth_or_hard_client_error(RuntimeError("connection reset")) == (False, False)


def _status_error(url: str, status: int) -> httpx.HTTPStatusError:
    """The exception ``raise_for_status`` raises: its message embeds the request URL."""
    response = httpx.Response(status, request=httpx.Request("POST", url))
    with pytest.raises(httpx.HTTPStatusError) as exc_info:
        response.raise_for_status()
    return exc_info.value


class TestStatusDecidesNotTheUrlInTheMessage:
    """``HTTPStatusError``'s text carries the URL; a port, tenant id or path segment in it is not a status."""

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:59403/mcp",
            "http://127.0.0.1:54010/mcp",
            "http://127.0.0.1:54000/mcp",
            "http://127.0.0.1:54220/mcp",
            "https://mcp.example.com/tenant/4031/mcp",
            "https://mcp.example.com/forbidden-zone/mcp",
            "https://authentication.example.com/mcp",
            "https://mcp.example.com/validation/bad-request/mcp",
        ],
    )
    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    def test_transient_status_stays_retryable_whatever_the_url_says(self, url: str, status: int) -> None:
        exc = _status_error(url, status)

        assert is_auth_or_hard_client_error(exc) == (False, False)
        assert is_retryable_mcp_error(exc) is True

    @pytest.mark.parametrize(
        ("status", "expected"),
        [(401, (True, False)), (403, (True, False)), (400, (False, True)), (422, (False, True))],
    )
    def test_the_status_still_classifies_when_the_url_is_clean(self, status: int, expected: tuple[bool, bool]) -> None:
        assert is_auth_or_hard_client_error(_status_error("https://mcp.example.com/mcp", status)) == expected

    def test_the_status_wins_over_a_message_that_says_otherwise(self) -> None:
        class _Upstream503(Exception):
            response = SimpleNamespace(status_code=503)

        assert is_auth_or_hard_client_error(_Upstream503("401 unauthorized: bad request")) == (False, False)
        assert is_auth_or_hard_client_error(RuntimeError("401 unauthorized")) == (True, False), "no status: by text"


class TestTextFallbackWithoutAStatus:
    @pytest.mark.parametrize("text", ["got 401", "HTTP 403.", "(422)", "status=400", "401"])
    def test_a_status_as_a_whole_number_matches(self, text: str) -> None:
        assert is_auth_or_hard_client_error(RuntimeError(text)) != (False, False)

    @pytest.mark.parametrize("text", ["port 59403", "id 4031", "build 14010", "took 1422ms", "0x4000"])
    def test_digits_inside_a_longer_number_do_not_match(self, text: str) -> None:
        assert is_auth_or_hard_client_error(RuntimeError(text)) == (False, False)

    @pytest.mark.parametrize(
        "text",
        [
            "connection failed for http://127.0.0.1:59403/mcp",
            "GET https://forbidden.example.com/authentication/validation failed: connection reset",
            "wss://host:54010/mcp closed",
        ],
    )
    def test_a_url_in_the_message_is_not_evidence(self, text: str) -> None:
        assert is_auth_or_hard_client_error(RuntimeError(text)) == (False, False)

    def test_words_outside_a_url_still_match(self) -> None:
        text = "server said unauthorized while calling http://127.0.0.1:59403/mcp"

        assert is_auth_or_hard_client_error(RuntimeError(text)) == (True, False)


class TestIsRetryableMcpError:
    def test_auth_error_not_retryable(self) -> None:
        assert is_retryable_mcp_error(RuntimeError("401 unauthorized")) is False

    def test_hard_client_error_not_retryable(self) -> None:
        assert is_retryable_mcp_error(RuntimeError("400 bad request")) is False

    def test_unclassified_error_is_retryable(self) -> None:
        assert is_retryable_mcp_error(RuntimeError("connection reset")) is True


class TestLogRetryBeforeSleep:
    def _fake_state(self, exc: BaseException, *, attempt_number: int = 1, delay: float = 0.5):
        outcome = MagicMock()
        outcome.failed = True
        outcome.exception.return_value = exc
        return SimpleNamespace(
            outcome=outcome,
            next_action=SimpleNamespace(sleep=delay),
            attempt_number=attempt_number,
            retry_object=SimpleNamespace(stop=SimpleNamespace(max_attempt_number=3)),
        )

    def test_logs_root_caused_type_name_not_wrapper(self, caplog: pytest.LogCaptureFixture) -> None:
        """Regression: the log must name the root-cause type, not the wrapper (e.g. 'ExceptionGroup'),
        which tells an operator nothing about the actual transient failure."""
        root = ValueError("actual transient failure")
        group = ExceptionGroup("group", [root])
        with caplog.at_level(logging.WARNING):
            log_retry_before_sleep(self._fake_state(group), source_name="src", action="load")
        assert "ValueError" in caplog.text
        assert "actual transient failure" in caplog.text
        assert "ExceptionGroup" not in caplog.text

    def test_no_outcome_is_a_noop(self) -> None:
        state = SimpleNamespace(outcome=None)
        log_retry_before_sleep(state, source_name="src", action="load")  # must not raise

    def test_successful_outcome_is_a_noop(self, caplog: pytest.LogCaptureFixture) -> None:
        state = SimpleNamespace(outcome=SimpleNamespace(failed=False))
        with caplog.at_level(logging.WARNING):
            log_retry_before_sleep(state, source_name="src", action="load")
        assert caplog.text == ""
