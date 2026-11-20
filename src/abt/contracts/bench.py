"""Run-scoped hooks ``abt bench`` binds around each benchmark run.

All default to "off", so a normal ``abt run`` / ``abt dispatch`` is unaffected:

* :data:`current_benchmark_active` — true for the whole ``abt bench`` invocation: lifecycle handlers
  (``on_success`` / ``on_failure``) don't fire, so a failed run never posts a failure notice.
* :data:`current_stubbed_tools` — tools that must never execute, each with its canned responses
  (``[(when_args, returns), ...]``, first match wins). The agent factory swaps them for stubs;
  a call with no matching response gets :data:`STUBBED_TOOL_MESSAGE`. The call is still visible
  in ``RunResult.tools_used``.
* :data:`current_node_observer` — told when a workflow node starts and ends, so the bench view can show
  which node each running case is in.
* :data:`current_installed_stubs` — the stub names actually swapped in during a run, so a
  ``stub_tools`` name that matched no tool stops the benchmark.
"""

from __future__ import annotations

import contextvars
from collections.abc import Callable, Mapping
from typing import Any

current_benchmark_active: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "abt_current_benchmark_active", default=False
)

#: ``{tool_name: ((when_args, returns), ...)}``
StubResponses = Mapping[str, tuple[tuple[Mapping[str, Any], str], ...]]

current_stubbed_tools: contextvars.ContextVar[StubResponses | None] = contextvars.ContextVar(
    "abt_current_stubbed_tools", default=None
)

#: Stub names actually installed during the current run (filled by the agent factory), so a
#: benchmark can fail when a ``stub_tools`` name matched no tool.
current_installed_stubs: contextvars.ContextVar[set[str] | None] = contextvars.ContextVar(
    "abt_current_installed_stubs", default=None
)

#: ``observer(node, running)``: ``True`` when *node* starts, ``False`` when it ends.
NodeObserver = Callable[[str, bool], None]

current_node_observer: contextvars.ContextVar[NodeObserver | None] = contextvars.ContextVar(
    "abt_current_node_observer", default=None
)

#: Tools Deep Agents middleware adds after ``config.tools`` is resolved; they can't be stubbed.
UNSTUBBABLE_TOOLS = frozenset({"ls", "read_file", "write_file", "edit_file", "glob", "grep", "write_todos", "task"})

STUBBED_TOOL_MESSAGE = "Not executed: this tool is stubbed during `abt bench`. Assume it would have succeeded."


__all__ = [
    "STUBBED_TOOL_MESSAGE",
    "UNSTUBBABLE_TOOLS",
    "NodeObserver",
    "StubResponses",
    "current_benchmark_active",
    "current_installed_stubs",
    "current_node_observer",
    "current_stubbed_tools",
]
