"""``tool_retry`` must not repeat a tool call that may already have reached the service."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import httpx2
import pytest
from langchain_core.messages import ToolMessage
from langchain_core.tools import StructuredTool

from abt.middleware.builtins import _tool_retry_factory
from abt.middleware.registry import FactoryContext, parse_middleware_config

_CONFIG = {"max_retries": 2, "initial_delay": 0.0, "backoff_factor": 0.0}


def _middleware() -> Any:
    config = parse_middleware_config("tool_retry", _CONFIG, _tool_retry_factory)
    return _tool_retry_factory(config, FactoryContext())[0]


def _tool(name: str, *, metadata: dict[str, Any] | None = None) -> StructuredTool:
    return StructuredTool.from_function(func=lambda: "ok", name=name, description="fake", metadata=metadata)


def _mcp_annotations(**hints: bool) -> dict[str, Any]:
    return {"mcp": {"tool": {"annotations": hints}}}


def _with_context(error: Exception, context: Exception) -> Exception:
    """*error* as Python leaves it when raised inside ``except`` for *context* (no ``from``)."""
    error.__context__ = context
    return error


def _run(tool: StructuredTool, errors: list[Exception]) -> tuple[Any, list[int]]:
    """Call *tool* through the middleware; each attempt raises the next of *errors*, then succeeds."""
    attempts: list[int] = []

    def handler(request: Any) -> ToolMessage:
        attempts.append(1)
        if len(attempts) <= len(errors):
            raise errors[len(attempts) - 1]
        return ToolMessage(content="ok", tool_call_id="c1")

    request = SimpleNamespace(tool=tool, tool_call={"id": "c1", "name": tool.name, "args": {}})
    return _middleware().wrap_tool_call(request, handler), attempts


def test_write_tool_is_not_retried_after_a_post_send_failure():
    result, attempts = _run(_tool("post_message"), [httpx.ReadTimeout("response never arrived")])

    assert len(attempts) == 1
    assert isinstance(result, ToolMessage)
    assert result.status == "error"


def test_tool_without_hints_is_treated_as_a_write():
    _, attempts = _run(_tool("anything", metadata=_mcp_annotations(title="x")), [TimeoutError("slow")])

    assert len(attempts) == 1


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ConnectTimeout("no handshake"),
        ConnectionRefusedError("refused"),
        httpx2.ConnectError("refused"),
        httpx2.PoolTimeout("no free connection"),
    ],
    ids=["httpx-connect", "httpx-connect-timeout", "refused", "httpx2-connect", "httpx2-pool"],
)
def test_write_tool_is_retried_when_the_request_never_left(error):
    result, attempts = _run(_tool("post_message"), [error, error])

    assert len(attempts) == 3
    assert result.status != "error"


def test_pre_send_failure_wrapped_in_another_error_still_retries():
    wrapped = RuntimeError("tool failed")
    wrapped.__cause__ = httpx.ConnectError("refused")

    _, attempts = _run(_tool("post_message"), [wrapped])

    assert len(attempts) == 2


def test_mcp_client_connect_failure_retries_a_write_tool():
    # FastMCP reports a refused connection as RuntimeError caused by an `httpx2` error.
    wrapped = RuntimeError("Client failed to connect: All connection attempts failed")
    wrapped.__cause__ = httpx2.ConnectError("All connection attempts failed")

    _, attempts = _run(_tool("post_message"), [wrapped, wrapped])

    assert len(attempts) == 3


@pytest.mark.parametrize("error", [httpx.ReadTimeout("slow"), httpx2.ReadTimeout("slow")], ids=["httpx", "httpx2"])
def test_write_tool_is_not_retried_after_a_post_send_failure_from_either_http_client(error):
    _, attempts = _run(_tool("post_message"), [error])

    assert len(attempts) == 1


def test_post_send_failure_after_a_handled_connect_failure_is_not_retried():
    # A tool that fails over to a second endpoint: the first ConnectError becomes the implicit
    # `__context__` of the fallback's ReadTimeout, which was sent.
    error = _with_context(httpx.ReadTimeout("fallback never answered"), httpx.ConnectError("primary down"))
    assert isinstance(error.__context__, httpx.ConnectError)

    _, attempts = _run(_tool("post_message"), [error])

    assert len(attempts) == 1


def test_connect_failure_with_only_an_implicit_context_still_retries():
    # `requests` re-raises its own ConnectionError inside the handler for the urllib3 one, with no `from`.
    error = _with_context(OSError("Max retries exceeded"), ConnectionRefusedError("refused"))

    _, attempts = _run(_tool("post_message"), [error])

    assert len(attempts) == 2


@pytest.mark.parametrize(
    "tool",
    [
        _tool("fetch_logs", metadata={"idempotent": True}),
        _tool("lookup", metadata=_mcp_annotations(read_only_hint=True)),
        _tool("upsert", metadata=_mcp_annotations(read_only_hint=False, idempotent_hint=True)),
        _tool("read_file"),
    ],
    ids=["declared-idempotent", "mcp-read-only", "mcp-idempotent", "builtin-read"],
)
def test_read_only_tool_still_retries_a_transient_error(tool):
    result, attempts = _run(tool, [httpx.ReadTimeout("slow"), RuntimeError("503")])

    assert len(attempts) == 3
    assert result.status != "error"


def test_async_write_tool_is_not_retried_after_a_post_send_failure():
    attempts: list[int] = []

    async def handler(request: Any) -> ToolMessage:
        attempts.append(1)
        raise httpx.ReadTimeout("response never arrived")

    tool = _tool("post_message")
    request = SimpleNamespace(tool=tool, tool_call={"id": "c1", "name": tool.name, "args": {}})

    result = asyncio.run(_middleware().awrap_tool_call(request, handler))

    assert len(attempts) == 1
    assert result.status == "error"


def _status_error(code: int) -> Exception:
    request = httpx.Request("POST", "https://mcp.example.internal/")
    return httpx.HTTPStatusError(str(code), request=request, response=httpx.Response(code, request=request))


def _bad_gateway() -> Exception:
    return _status_error(502)


_IDEMPOTENT = {"idempotent": True}


def test_exhausted_retries_tell_the_model_not_to_repeat_the_call():
    tool = _tool("fetch_logs", metadata=_IDEMPOTENT)

    result, attempts = _run(tool, [_bad_gateway(), _bad_gateway(), _bad_gateway()])

    assert len(attempts) == 3
    assert result.status == "error"
    assert "HTTP 502" in result.content
    assert "exhausted after 3 attempts" in result.content
    assert "say in your answer that it was unavailable" in result.content


@pytest.mark.parametrize(
    "error",
    [
        _status_error(429),
        _status_error(503),
        httpx.ReadTimeout("slow"),
        RuntimeError("Connection closed"),
        ExceptionGroup("unhandled errors in a TaskGroup", [_bad_gateway()]),
    ],
    ids=["429", "503", "timeout", "connection-closed", "wrapped-in-task-group"],
)
def test_every_transient_failure_gets_the_exhausted_note(error):
    result, attempts = _run(_tool("fetch_logs", metadata=_IDEMPOTENT), [error] * 3)

    assert len(attempts) == 3
    assert "exhausted after 3 attempts" in result.content


@pytest.mark.parametrize(
    "error",
    [_status_error(400), _status_error(404), ValueError("bad argument")],
    ids=["400", "404", "bad-argument"],
)
def test_a_failure_the_model_can_correct_is_not_reported_as_unavailable(error):
    result, attempts = _run(_tool("fetch_logs", metadata=_IDEMPOTENT), [error] * 3)

    assert len(attempts) == 3
    assert result.status == "error"
    assert "exhausted" not in result.content
    assert "say in your answer" not in result.content


def test_async_exhausted_retries_tell_the_model_not_to_repeat_the_call():
    async def handler(request: Any) -> ToolMessage:
        raise _bad_gateway()

    tool = _tool("fetch_logs", metadata=_IDEMPOTENT)
    request = SimpleNamespace(tool=tool, tool_call={"id": "c1", "name": tool.name, "args": {}})

    result = asyncio.run(_middleware().awrap_tool_call(request, handler))

    assert "exhausted after 3 attempts" in result.content


def test_a_call_that_was_never_retried_is_not_reported_as_exhausted():
    result, attempts = _run(_tool("post_message"), [httpx.ReadTimeout("response never arrived")])

    assert len(attempts) == 1
    assert "exhausted" not in result.content


def test_a_write_that_failed_after_being_sent_is_not_reported_as_unavailable():
    # Retried once before the request left, then timed out after it was sent: it may have been applied.
    result, attempts = _run(_tool("post_message"), [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])

    assert len(attempts) == 2
    assert result.status == "error"
    assert "exhausted" not in result.content
