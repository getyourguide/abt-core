"""Tool-body runtime cap — bounds tool execution wall-clock, independent of approvals.

Confirmation gating lives in :class:`langchain.agents.middleware.human_in_the_loop.HumanInTheLoopMiddleware`.
This module only handles :class:`abt.infra.tool_runtime.ToolRuntimePolicy` — "how long may the tool
body itself run once invoked" — as a ``wrap_tool_call`` middleware installed innermost by
:func:`abt.runtime.middleware_builder.build_agent_middleware`, so the timeout clock covers the tool
body only (not retries or other wrappers) and the terminal ``ToolMessage`` keeps the call's id.

When the agent also declares ``run_timeout``, every tool call (except the exempt ones, see
``deadline_exempt_tools``) is additionally bounded by the time left before the graceful deadline. Like
``execution_timeout``, the deadline is enforced on the async path only. ``RunTimeoutMiddleware`` only evaluates that deadline between graph steps, so a
tool that blocks past it would otherwise starve the synthesis turn the deadline exists to guarantee.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from abt.infra.llm.run_timeout_middleware import graceful_budget_remaining
from abt.infra.tool_runtime import ToolRuntimePolicy
from abt.log import get_logger

_log = get_logger(__name__)

__all__ = ["ToolRuntimeCapMiddleware"]

EXECUTION_TIMEOUT_CONTENT_PREFIX: str = "[ABT_EXECUTION_TIMEOUT]"
RUN_DEADLINE_CONTENT_PREFIX: str = "[ABT_RUN_DEADLINE]"


def _execution_timeout_tool_msg(timeout_seconds: float, *, tool_name: str, tool_call_id: str) -> ToolMessage:
    """Terminal ``ToolMessage`` when the tool body exceeds its budget.

    Phrased as a final decision (not a retryable transport blip) so frontier
    LLMs don't re-emit the identical tool call and restart the clock.
    """
    content = (
        f"{EXECUTION_TIMEOUT_CONTENT_PREFIX} Tool execution exceeded its "
        f"configured budget of {timeout_seconds:g}s and was cancelled. "
        "This is a terminal failure for this tool call — do NOT retry with "
        "the same arguments. Either report the timeout to the user or try "
        "a different tool / smaller payload."
    )
    return ToolMessage(status="error", content=content, name=tool_name, tool_call_id=tool_call_id)


def _run_deadline_tool_msg(timeout_seconds: float, *, tool_name: str, tool_call_id: str) -> ToolMessage:
    """Terminal ``ToolMessage`` when a tool call is cut off by the run's graceful deadline.

    Tells the model to stop and answer: the next model turn is the synthesis turn, and a retry would only
    start another call that cannot finish.
    """
    content = (
        f"{RUN_DEADLINE_CONTENT_PREFIX} The run's time budget is spent, so this tool call was cancelled "
        f"after {timeout_seconds:g}s. This is a terminal failure for this tool call — do NOT retry it or "
        "start new tool calls. Produce your final answer now from the evidence already in this conversation."
    )
    return ToolMessage(status="error", content=content, name=tool_name, tool_call_id=tool_call_id)


class ToolRuntimeCapMiddleware(AgentMiddleware):
    """Cancel a tool body that runs past its ``execution_timeout`` or past the run's graceful deadline."""

    def __init__(
        self,
        tool_runtimes: dict[str, ToolRuntimePolicy],
        *,
        graceful_timeout_seconds: float | None = None,
        deadline_exempt_tools: frozenset[str] = frozenset(),
    ) -> None:
        """*deadline_exempt_tools* are never cut off by the graceful deadline (their ``execution_timeout`` still applies)."""
        super().__init__()
        self._graceful_timeout_seconds = graceful_timeout_seconds
        self._deadline_exempt_tools = deadline_exempt_tools
        self._timeouts = {
            name: policy.execution_timeout
            for name, policy in tool_runtimes.items()
            if policy.execution_timeout is not None
        }

    def _deadline_budget(self, request: Any, tool_name: str) -> float | None:
        """Seconds until the graceful deadline, or ``None`` when it does not limit this call.

        A call that starts after the deadline (say, approved after a long human wait) is not cut off by it:
        the synthesis turn follows as soon as the call returns.
        """
        if tool_name in self._deadline_exempt_tools:
            return None
        remaining = graceful_budget_remaining(getattr(request, "state", None), self._graceful_timeout_seconds)
        return remaining if remaining is not None and remaining > 0 else None

    @property
    def name(self) -> str:
        return "ToolRuntimeCapMiddleware"

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        tool_name = str(request.tool_call.get("name") or "")
        if tool_name in self._timeouts:
            raise RuntimeError(
                f"Tool {tool_name!r} has a runtime cap and cannot be invoked synchronously. Use ainvoke / astream."
            )
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        tool_name = str(request.tool_call.get("name") or "")
        tool_call_id = str(request.tool_call.get("id") or "")
        execution_timeout = self._timeouts.get(tool_name)
        deadline_budget = self._deadline_budget(request, tool_name)
        # The tighter of the two limits wins, and decides which terminal message the model reads.
        limited_by_deadline = deadline_budget is not None and (
            execution_timeout is None or deadline_budget < execution_timeout
        )
        timeout = deadline_budget if limited_by_deadline else execution_timeout
        if timeout is None:
            return await handler(request)
        try:
            async with asyncio.timeout(timeout) as scope:
                return await handler(request)
        except TimeoutError:
            if not scope.expired():
                raise  # the tool raised it itself; not ours to report as a budget expiry
            if limited_by_deadline:
                _log.warning(
                    "Tool %r still running at the run's graceful deadline (budget %.2fs); returning terminal error "
                    "ToolMessage so the model can synthesize",
                    tool_name,
                    timeout,
                )
                return _run_deadline_tool_msg(timeout, tool_name=tool_name, tool_call_id=tool_call_id)
            _log.warning(
                "Tool %r exceeded execution_timeout=%.2fs; returning terminal error ToolMessage", tool_name, timeout
            )
            return _execution_timeout_tool_msg(timeout, tool_name=tool_name, tool_call_id=tool_call_id)
