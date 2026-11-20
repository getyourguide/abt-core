"""Defaults a missing/invalid `status` field on `write_todos` calls before validation.

LangChain's built-in `TodoListMiddleware` (opt-in via the `todo_list` abt middleware) requires every todo
to include `status: Literal["pending", "in_progress", "completed"]` with no default.
Models frequently omit it, producing a Pydantic "Field required" validation error that
wastes a retry. This middleware runs in `wrap_tool_call`, upstream of that validation,
and coerces the args before the tool's own schema check ever sees them.

This is a LangChain bug, not an abt-core feature — no upstream issue is filed for it.
Precedent (`deepagents#1327`, `langchain#37961`, `langchain#36139`) suggests maintainers
would decline a narrow validation-coercion patch like this one ("publish externally").
Delete this module once `TodoListMiddleware` defaults or coerces `status` upstream.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware

from abt.log import get_logger

logger = get_logger(__name__)

_VALID_STATUSES = {"pending", "in_progress", "completed"}
_DEFAULT_STATUS = "pending"


def _repair_todos_args(tool_call: dict[str, Any]) -> dict[str, Any] | None:
    """Return repaired args for a `write_todos` call, or None if no repair is needed."""
    if tool_call.get("name") != "write_todos":
        return None
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return None
    todos = args.get("todos")
    if not isinstance(todos, list):
        return None

    changed = False
    repaired_todos: list[Any] = []
    for todo in todos:
        if not isinstance(todo, dict) or todo.get("status") in _VALID_STATUSES:
            repaired_todos.append(todo)
            continue
        changed = True
        repaired_todos.append({**todo, "status": _DEFAULT_STATUS})

    if not changed:
        return None
    return {**args, "todos": repaired_todos}


class WriteTodosRepairMiddleware(AgentMiddleware):
    """Defaults missing/invalid `write_todos` todo `status` fields to `pending`."""

    @property
    def name(self) -> str:
        return "WriteTodosRepairMiddleware"

    def wrap_tool_call(self, request: Any, handler: Callable[[Any], Any]) -> Any:
        repaired_args = _repair_todos_args(request.tool_call)
        if repaired_args is not None:
            logger.warning("[WRITE_TODOS_REPAIR] defaulted missing/invalid status field(s) to %r", _DEFAULT_STATUS)
            request = request.override(tool_call={**request.tool_call, "args": repaired_args})
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Callable[[Any], Awaitable[Any]]) -> Any:
        repaired_args = _repair_todos_args(request.tool_call)
        if repaired_args is not None:
            logger.warning("[WRITE_TODOS_REPAIR] defaulted missing/invalid status field(s) to %r", _DEFAULT_STATUS)
            request = request.override(tool_call={**request.tool_call, "args": repaired_args})
        return await handler(request)
