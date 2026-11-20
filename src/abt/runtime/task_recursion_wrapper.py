"""Recover partial findings when a ``task``-delegated subagent hits GraphRecursionError."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.runnables import Runnable, RunnableConfig
from langgraph.errors import GraphRecursionError
from langgraph.pregel import Pregel

from abt.log import get_logger

_log = get_logger(__name__)

__all__ = [
    "TaskRecursionRecoveryMiddleware",
    "wrap_subagents_for_recursion_capture",
]

#: Holder dict installed by :class:`TaskRecursionRecoveryMiddleware` around a ``task`` call and
#: *mutated* (never re-set) by :class:`_CapturingRunnable`: LangChain runs tool bodies in a task
#: with a copied context, so a ``ContextVar.set`` there would never reach the middleware.
_partial_capture: ContextVar[dict[str, Any] | None] = ContextVar("_partial_capture", default=None)


def _record_partial(subagent: str, messages: list[Any]) -> None:
    holder = _partial_capture.get()
    if holder is not None:
        holder.update({"subagent": subagent, "messages": messages})


_MAX_JSON_CHARS = 4096
_MAX_FINDINGS = 5
_SNIPPET_CHARS = 500


def _message_text(msg: Any) -> str:
    if isinstance(msg, AIMessage):
        text = msg.text if hasattr(msg, "text") else str(msg.content or "")
        return str(text).strip()
    if isinstance(msg, ToolMessage):
        return str(msg.content or "").strip()
    content = getattr(msg, "content", "") or ""
    if isinstance(content, list):
        content = " ".join(str(c) for c in content)
    return str(content).strip()


def _extract_partial_findings(messages: list[Any], *, n: int = _MAX_FINDINGS) -> list[str]:
    findings: list[str] = []
    for msg in reversed(messages):
        text = _message_text(msg)
        if not text or text.startswith("GraphRecursionError"):
            continue
        if isinstance(msg, ToolMessage):
            name = getattr(msg, "name", "") or "tool"
            findings.append(f"{name}: {text[:_SNIPPET_CHARS]}")
        else:
            findings.append(text[:_SNIPPET_CHARS])
        if len(findings) >= n:
            break
    return list(reversed(findings))


def _partial_json(*, subagent_type: str, findings: list[str]) -> str:
    trimmed = list(findings)
    snippet_len = _SNIPPET_CHARS

    while True:
        payload = {
            "status": "partial",
            "error": "recursion_limit_reached",
            "subagent": subagent_type,
            "partial_findings": [f[:snippet_len] for f in trimmed],
            "recommendation": "Do not retry this specialist. Synthesise from partial_findings.",
        }
        text = json.dumps(payload, ensure_ascii=False)
        if len(text) <= _MAX_JSON_CHARS:
            return text
        if len(trimmed) > 1:
            trimmed.pop(0)
            continue
        if snippet_len > 32:
            snippet_len //= 2
            continue
        payload["partial_findings"] = [trimmed[0][:32]] if trimmed else []
        return json.dumps(payload, ensure_ascii=False)


class _CapturingRunnable:
    """Wrap a subagent runnable; stash message history on GraphRecursionError."""

    def __init__(self, inner: Runnable, name: str) -> None:
        self._inner = inner
        self._name = name

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def _is_graph(self) -> bool:
        # Only a LangGraph graph can raise GraphRecursionError and honours ``stream_mode``; any other runnable (a
        # remote loom agent is a ``RunnableLambda``) is called as it is, or it rejects the keyword.
        return isinstance(self._inner, Pregel)

    def with_config(self, config: RunnableConfig | None = None, **kwargs: Any) -> _CapturingRunnable:
        # deepagents re-binds every CompiledSubAgent runnable via ``with_config`` (run name /
        # metadata); delegating that through ``__getattr__`` would return the bare inner graph
        # and silently drop the capture.
        return _CapturingRunnable(self._inner.with_config(config, **kwargs), self._name)

    def invoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        messages: list[Any] = []
        try:
            if self._is_graph:
                last: Any = None
                for chunk in self._inner.stream(input, config, stream_mode="values", **kwargs):
                    if isinstance(chunk, dict) and "messages" in chunk:
                        messages = chunk["messages"]
                    last = chunk
                if last is not None:
                    return last
            return self._inner.invoke(input, config, **kwargs)
        except GraphRecursionError:
            _record_partial(self._name, messages)
            raise

    async def ainvoke(self, input: Any, config: RunnableConfig | None = None, **kwargs: Any) -> Any:
        messages: list[Any] = []
        try:
            if self._is_graph:
                last: Any = None
                async for chunk in self._inner.astream(input, config, stream_mode="values", **kwargs):
                    if isinstance(chunk, dict) and "messages" in chunk:
                        messages = chunk["messages"]
                    last = chunk
                if last is not None:
                    return last
            return await self._inner.ainvoke(input, config, **kwargs)
        except GraphRecursionError:
            _record_partial(self._name, messages)
            raise


class TaskRecursionRecoveryMiddleware(AgentMiddleware):
    """Turn a delegated subagent's ``GraphRecursionError`` into a partial-findings ``ToolMessage``.

    Wraps deepagents' ``task`` tool call; the subagent runnables themselves are wrapped by
    :func:`wrap_subagents_for_recursion_capture` so the message history up to the failure
    is available here.
    """

    @property
    def name(self) -> str:
        return "TaskRecursionRecoveryMiddleware"

    @staticmethod
    def _partial_message(request: Any, exc: GraphRecursionError) -> ToolMessage:
        call = request.tool_call
        args = call.get("args") or {}
        subagent_type = str(args.get("subagent_type") or "") if isinstance(args, dict) else ""
        cap = _partial_capture.get() or {}
        findings = _extract_partial_findings(cap.get("messages") or [])
        if not findings:
            findings = [str(exc)[:_SNIPPET_CHARS]]
        sub = str(cap.get("subagent") or subagent_type or "unknown")
        _log.warning("[TASK_RECURSION] subagent=%r partial_findings=%d", sub, len(findings))
        return ToolMessage(
            content=_partial_json(subagent_type=sub, findings=findings),
            name=call.get("name"),
            tool_call_id=call.get("id") or "",
        )

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        if request.tool_call.get("name") != "task":
            return handler(request)
        token = _partial_capture.set({})
        try:
            return handler(request)
        except GraphRecursionError as exc:
            return self._partial_message(request, exc)
        finally:
            _partial_capture.reset(token)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        if request.tool_call.get("name") != "task":
            return await handler(request)
        token = _partial_capture.set({})
        try:
            return await handler(request)
        except GraphRecursionError as exc:
            return self._partial_message(request, exc)
        finally:
            _partial_capture.reset(token)


def wrap_subagents_for_recursion_capture(subagents: list[Any]) -> list[Any]:
    """Wrap each CompiledSubAgent runnable to capture partial message history."""
    wrapped: list[Any] = []
    for sub in subagents:
        if not isinstance(sub, dict):
            wrapped.append(sub)
            continue
        runnable = sub.get("runnable")
        name = str(sub.get("name") or "subagent")
        if runnable is None or isinstance(runnable, _CapturingRunnable):
            wrapped.append(sub)
            continue
        wrapped.append({**sub, "runnable": _CapturingRunnable(runnable, name)})
    return wrapped
