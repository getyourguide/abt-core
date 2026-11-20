"""Unit tests for abt.infra.llm.tool_error_unwrap."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

from abt.infra.llm.tool_error_unwrap import format_tool_error


def test_unwraps_exception_group_with_httpx_style_error() -> None:
    """Real scenario: httpx.HTTPStatusError wrapped in ExceptionGroup."""
    inner = Exception("Server error")
    inner.response = Mock(status_code=502, reason_phrase="Bad Gateway")
    eg = ExceptionGroup("unhandled errors in a TaskGroup (1 sub-exception)", [inner])
    result = format_tool_error(eg)
    assert "502" in result
    assert "server error" in result.lower()
    assert "transient" in result.lower()


def test_unwraps_nested_exception_group() -> None:
    inner_exc = Exception("not found")
    inner_exc.response = Mock(status_code=404, reason_phrase="Not Found")
    inner = ExceptionGroup("inner", [inner_exc])
    outer = ExceptionGroup("outer", [inner])
    result = format_tool_error(outer)
    assert "404" in result
    assert "client error" in result.lower()


def test_timeout_error() -> None:
    result = format_tool_error(TimeoutError("request timed out after 30s"))
    assert "timed out" in result.lower()
    assert "try a different approach" in result.lower()


def test_connection_error() -> None:
    result = format_tool_error(ConnectionError("Cannot connect to host api.example.com"))
    assert "connection error" in result.lower()


def test_plain_exception_with_message() -> None:
    result = format_tool_error(RuntimeError("something went wrong"))
    assert "RuntimeError" in result
    assert "something went wrong" in result


def test_plain_exception_without_message() -> None:
    result = format_tool_error(RuntimeError())
    assert "RuntimeError" in result


def test_http_429_rate_limit() -> None:
    exc = Exception("rate limited")
    exc.status = 429
    eg = ExceptionGroup("task group", [exc])
    result = format_tool_error(eg)
    assert "429" in result
    assert "rate limit" in result.lower()


def test_http_status_code_attribute() -> None:

    class HttpError(Exception):
        status_code = 503

    result = format_tool_error(HttpError("service down"))
    assert "503" in result
    assert "server error" in result.lower()


def test_aiohttp_style_status_attribute() -> None:

    class AioHttpError(Exception):
        status = 502
        message = "Bad Gateway"

    result = format_tool_error(AioHttpError("server error"))
    assert "502" in result
    assert "Bad Gateway" in result


def test_exception_group_skips_taskgroup_teardown_noise() -> None:
    """A CancelledError from anyio TaskGroup teardown must not mask the real cause."""
    real_cause = Exception("Server error")
    real_cause.response = Mock(status_code=502, reason_phrase="Bad Gateway")
    noisy = BaseExceptionGroup("wrapper", [asyncio.CancelledError(), real_cause])
    result = format_tool_error(noisy)
    assert "502" in result
    assert "cancelled" not in result.lower()


def test_exception_group_with_empty_message_leaf() -> None:
    """ExceptionGroup whose leaf has an empty message doesn't crash."""
    eg = ExceptionGroup("wrapper", [RuntimeError("")])
    result = format_tool_error(eg)
    assert "RuntimeError" in result


def test_connection_error_without_http_status_falls_through() -> None:
    """ConnectionError without status attrs uses the connection heuristic."""
    result = format_tool_error(ConnectionError("502 Bad Gateway"))
    assert "connection error" in result.lower()


def test_4xx_replays_the_response_body() -> None:
    """The 4xx body is the only actionable content — it must survive classification."""
    import httpx

    request = httpx.Request("POST", "https://api.example.internal/v1/invoke")
    body = '{"message":"The value at toolConfig.tools.0 failed to satisfy constraint"}'
    exc = httpx.HTTPStatusError("400", request=request, response=httpx.Response(400, request=request, text=body))
    result = format_tool_error(ExceptionGroup("unhandled errors in a TaskGroup", [exc]))
    assert "400" in result
    assert "failed to satisfy constraint" in result
    # 4xx must not advise a blind retry — repeating an unchanged malformed request just fails again.
    assert "try again" not in result.lower()


def test_5xx_and_429_also_keep_the_detail() -> None:
    server = Exception("upstream exploded")
    server.status_code = 503
    assert "upstream exploded" in format_tool_error(server)

    throttled = Exception("slow down: 12 req/s over quota")
    throttled.status = 429
    assert "over quota" in format_tool_error(throttled)


def test_detail_is_truncated_and_whitespace_collapsed() -> None:
    """A giant HTML error page must not blow the model's context on every retry."""
    import httpx

    request = httpx.Request("GET", "https://api.example.internal/v1/thing")
    body = "<html>\n  <body>\n    " + ("x" * 5000) + "\n  </body>\n</html>"
    exc = httpx.HTTPStatusError("503", request=request, response=httpx.Response(503, request=request, text=body))
    result = format_tool_error(exc)
    assert "(truncated)" in result
    assert len(result) < 800
    assert "\n" not in result


def test_unreadable_response_body_falls_back_to_str() -> None:
    """A body that raises on read (unread stream) must not break error formatting."""

    class Unreadable:
        status_code = 400

        @property
        def text(self) -> str:
            raise RuntimeError("Attempted to access streaming response content")

    exc = Exception("ValidationException: bad input")
    exc.response = Unreadable()
    result = format_tool_error(exc)
    assert "400" in result
    assert "ValidationException: bad input" in result


def test_empty_message_and_body_adds_no_detail_clause() -> None:
    """Nothing to say means no dangling 'Details:' — the classification sentence stands alone."""

    class Empty(Exception):
        status_code = 404

    result = format_tool_error(Empty())
    assert "404" in result
    assert "Details:" not in result
    # ...and the guidance must not promise details it isn't carrying.
    assert "below" not in result.lower()


def test_whitespace_only_body_falls_back_to_the_exception_message() -> None:
    """A blank body is truthy — picking it would suppress a message that did say something."""
    import httpx

    request = httpx.Request("POST", "https://api.example.internal/v1/invoke")
    response = httpx.Response(400, request=request, text="   \n  ")
    exc = httpx.HTTPStatusError("ValidationException: empty field", request=request, response=response)
    result = format_tool_error(exc)
    assert "ValidationException: empty field" in result


def test_credentials_in_a_rejected_body_are_redacted() -> None:
    """A 401 body echoing the rejected credential must not reach the model verbatim."""
    import httpx

    request = httpx.Request("GET", "https://api.example.internal/v1/thing")
    body = '{"error":"invalid token","received":"Bearer sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA"}'
    exc = httpx.HTTPStatusError("401", request=request, response=httpx.Response(401, request=request, text=body))
    result = format_tool_error(exc)
    assert "invalid token" in result  # the actionable part survives
    assert "sk-ant-api03-AAAAAAAAAAAAAAAAAAAAAAAA" not in result


def test_unclassified_error_message_is_redacted() -> None:
    result = format_tool_error(
        RuntimeError("rejected Authorization: Bearer sk-ant-abcdefghijklmnopqrstuvwxyz0123456789")
    )
    assert result.startswith("Tool failed (RuntimeError): rejected Authorization")
    assert "sk-ant-" not in result


def test_build_tool_error_middleware_formats_exceptions_and_lets_control_flow_through() -> None:
    from langchain_core.messages import ToolMessage
    from langgraph.errors import GraphInterrupt

    from abt.infra.llm.tool_error_unwrap import build_tool_error_middleware

    mw = build_tool_error_middleware()
    request = Mock(tool_call={"name": "fetch", "id": "c1", "args": {}}, tool=None)

    def _raise(exc: BaseException):
        def _handler(_request):
            raise exc

        return _handler

    inner = Exception("boom")
    inner.response = Mock(status_code=503, reason_phrase="Service Unavailable", text="")
    msg = mw.wrap_tool_call(request, _raise(ExceptionGroup("unhandled errors in a TaskGroup", [inner])))
    assert isinstance(msg, ToolMessage)
    assert (msg.tool_call_id, msg.status) == ("c1", "error")
    assert msg.content == format_tool_error(inner)
    assert msg.content.startswith("Tool failed: HTTP 503 Service Unavailable (server error).")

    ok = ToolMessage(content="fine", tool_call_id="c1")
    assert mw.wrap_tool_call(request, lambda _r: ok) is ok

    try:
        mw.wrap_tool_call(request, _raise(GraphInterrupt(())))
    except GraphInterrupt:
        pass
    else:  # pragma: no cover - assertion path
        raise AssertionError("interrupts must propagate, not become a tool error")
