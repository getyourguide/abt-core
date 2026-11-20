"""``error_summary``: the one-line, redacted text logs and trace spans show for a failed call."""

from __future__ import annotations

import asyncio

import httpx

from abt.infra.exception_root_cause import error_summary


def _group(*causes: BaseException) -> BaseExceptionGroup:
    return BaseExceptionGroup("unhandled errors in a TaskGroup", list(causes))


def test_plain_exception_is_its_own_text() -> None:
    assert error_summary(ValueError("bad alert_id")) == "bad alert_id"


def test_cancellation_sentinel_is_not_shown_as_an_object_address() -> None:
    """LangGraph cancels in-flight tasks with a bare `object()`; its `str()` is a memory address."""
    summary = error_summary(asyncio.CancelledError(object()))

    assert "object at 0x" not in summary
    assert summary.startswith("CancelledError")


def test_cancellation_sentinel_inside_a_group_is_not_shown_as_an_object_address() -> None:
    """MCP tool calls fail as an ExceptionGroup, so a cancelled one arrives wrapped."""
    summary = error_summary(_group(asyncio.CancelledError(object())))

    assert "object at 0x" not in summary
    assert summary.startswith("CancelledError")


def test_cancellation_with_a_message_keeps_it() -> None:
    assert error_summary(asyncio.CancelledError("shutdown")) == "shutdown"


def test_group_collapses_to_root_cause_with_type() -> None:
    assert error_summary(_group(ConnectionError("refused"))) == "ConnectionError: refused"


def test_nested_groups_and_http_status_error() -> None:
    request = httpx.Request("POST", "https://mcp.example.com/")
    err = httpx.HTTPStatusError("Server error '502 Bad Gateway'", request=request, response=httpx.Response(502))

    assert error_summary(_group(_group(err))) == "HTTPStatusError: Server error '502 Bad Gateway'"


def test_group_with_empty_message_has_no_trailing_colon() -> None:
    assert error_summary(_group(TimeoutError())) == "TimeoutError"


def test_multiline_message_is_collapsed_to_one_line() -> None:
    assert error_summary(_group(RuntimeError("502\n\nFor more information\tcheck"))) == (
        "RuntimeError: 502 For more information check"
    )


def test_secrets_are_redacted_for_plain_and_grouped_errors() -> None:
    leaked = "rejected Bearer abcdefghijklmnop0123456789"

    assert "abcdefghijklmnop" not in error_summary(RuntimeError(leaked))
    assert "abcdefghijklmnop" not in error_summary(_group(RuntimeError(leaked)))


def test_long_message_is_truncated() -> None:
    summary = error_summary(_group(RuntimeError("x" * 5000)))

    assert len(summary) < 600
    assert summary.endswith("(truncated)")
