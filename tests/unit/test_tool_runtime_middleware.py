"""Unit tests for :class:`~abt.runtime.tool_runtime_middleware.ToolRuntimeCapMiddleware` limits.

The caps are exercised on the middleware directly; ``test_tool_call_middleware_stack.py`` covers the same
middleware inside real compiled graphs.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from langchain_core.messages import ToolMessage

from abt.infra.tool_runtime import ToolRuntimePolicy
from abt.runtime.tool_runtime_middleware import (
    EXECUTION_TIMEOUT_CONTENT_PREFIX,
    RUN_DEADLINE_CONTENT_PREFIX,
    ToolRuntimeCapMiddleware,
)


def _request(*, run_started_ago: float | None, name: str = "slow_tool") -> Any:
    state: dict[str, Any] = {} if run_started_ago is None else {"run_timeout_started_at": time.time() - run_started_ago}
    return SimpleNamespace(tool_call={"name": name, "id": "call-1", "args": {}}, state=state)


async def _hang(_request: Any) -> str:
    await asyncio.sleep(30)
    return "never"


async def _ok(_request: Any) -> str:
    return "done"


async def _slow_ok(_request: Any) -> str:
    await asyncio.sleep(0.2)
    return "done"


async def test_tool_running_past_the_graceful_deadline_is_cancelled_with_a_terminal_message() -> None:
    mw = ToolRuntimeCapMiddleware({}, graceful_timeout_seconds=10.0)

    started = time.monotonic()
    result = await mw.awrap_tool_call(_request(run_started_ago=9.9), _hang)

    assert time.monotonic() - started < 2
    assert isinstance(result, ToolMessage)
    assert result.status == "error"
    assert result.tool_call_id == "call-1"
    assert result.content.startswith(RUN_DEADLINE_CONTENT_PREFIX)


async def test_execution_timeout_tighter_than_the_deadline_keeps_its_own_message() -> None:
    mw = ToolRuntimeCapMiddleware(
        {"slow_tool": ToolRuntimePolicy(execution_timeout=0.05)}, graceful_timeout_seconds=600
    )

    result = await mw.awrap_tool_call(_request(run_started_ago=1.0), _hang)

    assert result.content.startswith(EXECUTION_TIMEOUT_CONTENT_PREFIX)


async def test_deadline_tighter_than_the_execution_timeout_wins() -> None:
    mw = ToolRuntimeCapMiddleware(
        {"slow_tool": ToolRuntimePolicy(execution_timeout=600)}, graceful_timeout_seconds=10.0
    )

    result = await mw.awrap_tool_call(_request(run_started_ago=9.9), _hang)

    assert result.content.startswith(RUN_DEADLINE_CONTENT_PREFIX)


async def test_tool_started_past_the_deadline_is_not_cut_off_by_it() -> None:
    """E.g. a call approved after a long human wait: the synthesis turn follows once it returns."""
    mw = ToolRuntimeCapMiddleware({}, graceful_timeout_seconds=10.0)

    assert await mw.awrap_tool_call(_request(run_started_ago=500.0), _slow_ok) == "done"


async def test_exempt_tool_is_not_cut_off_by_the_deadline() -> None:
    mw = ToolRuntimeCapMiddleware({}, graceful_timeout_seconds=10.0, deadline_exempt_tools=frozenset({"task"}))

    assert await mw.awrap_tool_call(_request(run_started_ago=9.99, name="task"), _slow_ok) == "done"


async def test_tool_named_like_an_exempt_one_is_capped_when_nothing_is_exempt() -> None:
    """On a leaf agent ``task`` is an ordinary tool, so it keeps the deadline."""
    mw = ToolRuntimeCapMiddleware({}, graceful_timeout_seconds=10.0)

    result = await mw.awrap_tool_call(_request(run_started_ago=9.99, name="task"), _slow_ok)

    assert result.content.startswith(RUN_DEADLINE_CONTENT_PREFIX)


async def test_a_timeout_raised_by_the_tool_itself_is_not_reported_as_a_budget_expiry() -> None:
    async def _raises(_request: Any) -> str:
        raise TimeoutError("socket read timed out")

    mw = ToolRuntimeCapMiddleware(
        {"slow_tool": ToolRuntimePolicy(execution_timeout=600)}, graceful_timeout_seconds=600.0
    )

    with pytest.raises(TimeoutError, match="socket read"):
        await mw.awrap_tool_call(_request(run_started_ago=1.0), _raises)


async def test_no_deadline_cap_before_the_run_clock_starts() -> None:
    """Without ``run_timeout_started_at`` in state (no ``run_timeout`` middleware) nothing bounds the tool."""
    mw = ToolRuntimeCapMiddleware({}, graceful_timeout_seconds=0.01)

    assert await mw.awrap_tool_call(_request(run_started_ago=None), _ok) == "done"


async def test_no_cap_at_all_is_a_passthrough() -> None:
    mw = ToolRuntimeCapMiddleware({})

    assert await mw.awrap_tool_call(_request(run_started_ago=500.0), _ok) == "done"
