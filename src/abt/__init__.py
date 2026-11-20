"""Public API for abt-core.

All heavy re-exports are resolved lazily via :pep:`562` ``__getattr__`` so
importing :mod:`abt` (or any of its submodules that happen to traverse the
package root) does **not** drag the runtime stack (``langchain_core``,
``langgraph``, ``deepagents``, …) into ``abt.cli``. The import budget test in
``tests/unit/test_track_b_invariants.py`` guards this invariant.

Access patterns:

- ``from abt import AgentBuildTool`` triggers :mod:`abt._tool`.
- ``from abt import agent`` triggers :mod:`abt.sdk`.
- ``from abt import WritableManifest`` triggers :mod:`abt.artifacts` (pydantic-only).

Nothing above happens at package import time.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = [
    "AbtRunner",
    "AbtRunnerResult",
    "AgentBuildTool",
    "AgentConfig",
    "BaseTool",
    "CallbackCompileReporter",
    "CompileReporter",
    "InjectedToolArg",
    "InjectedToolCallId",
    "ProjectContext",
    "RunResult",
    "StructuredTool",
    "ToolException",
    "ToolRuntime",
    "WritableManifest",
    "agent",
    "isolated_tool",
    "run_agent",
    "tool",
    "use_compile_reporter",
]


# Map each public name to ``(module, attr)`` for lazy resolution.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AgentBuildTool": ("abt._tool", "AgentBuildTool"),
    "AgentConfig": ("abt.runtime", "AgentConfig"),
    "AbtRunner": ("abt.runner", "AbtRunner"),
    "AbtRunnerResult": ("abt.runner", "AbtRunnerResult"),
    "CallbackCompileReporter": ("abt.sdk.reporting", "CallbackCompileReporter"),
    "CompileReporter": ("abt.sdk.reporting", "CompileReporter"),
    "ProjectContext": ("abt.project", "ProjectContext"),
    "RunResult": ("abt.core.orchestrator", "RunResult"),
    "WritableManifest": ("abt.artifacts", "WritableManifest"),
    "agent": ("abt.sdk", "agent"),
    "isolated_tool": ("abt.isolation", "isolated_tool"),
    "run_agent": ("abt.core.orchestrator", "run_agent"),
    # The tool API: LangChain's objects under abt's names, so authors never import LangChain.
    "BaseTool": ("abt.tools", "BaseTool"),
    "InjectedToolArg": ("abt.tools", "InjectedToolArg"),
    "InjectedToolCallId": ("abt.tools", "InjectedToolCallId"),
    "StructuredTool": ("abt.tools", "StructuredTool"),
    "ToolException": ("abt.tools", "ToolException"),
    "ToolRuntime": ("abt.tools", "ToolRuntime"),
    "tool": ("abt.tools", "tool"),
    "use_compile_reporter": ("abt.sdk.reporting", "use_compile_reporter"),
}


def __getattr__(name: str) -> Any:
    try:
        module_name, attr = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module 'abt' has no attribute {name!r}") from None
    import importlib

    module = importlib.import_module(module_name)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


if TYPE_CHECKING:
    from abt._tool import AgentBuildTool
    from abt.artifacts import WritableManifest
    from abt.core.orchestrator import RunResult, run_agent
    from abt.isolation import isolated_tool
    from abt.project import ProjectContext
    from abt.runner import AbtRunner, AbtRunnerResult
    from abt.runtime import AgentConfig
    from abt.sdk import agent
    from abt.sdk.reporting import (
        CallbackCompileReporter,
        CompileReporter,
        use_compile_reporter,
    )
    from abt.tools import (
        BaseTool,
        InjectedToolArg,
        InjectedToolCallId,
        StructuredTool,
        ToolException,
        ToolRuntime,
        tool,
    )
