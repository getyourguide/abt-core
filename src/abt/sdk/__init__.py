"""Public SDK: Python agents, provider Protocols, handlers, compile reporting.

Attributes are resolved lazily via :pep:`562` so merely referencing
:mod:`abt.sdk` does not eagerly pull in every submodule (e.g. ``reporting`` only
loads when :class:`CompileReporter` is accessed).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = [
    "CallbackCompileReporter",
    "CompileReporter",
    "ContextProvider",
    "ExposureDispatcher",
    "Handler",
    "HandlerContext",
    "SourceProvider",
    "agent",
    "build_triggerer_runner",
    "build_watch_runner",
    "build_worker_runner",
    "compile",
    "create",
    "discover",
    "dispatch",
    "extract_agents_from_module",
    "modify",
    "route",
    "run",
    "test",
    "triggerer",
    "use_compile_reporter",
    "watch",
    "worker",
]


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    # Not in ``__all__`` \u2014 exported as a semi-private attribute for tests that
    # assert on the agent-metadata marker string.
    "_AGENT_MARKER": ("abt.sdk.agents", "_AGENT_MARKER"),
    "CallbackCompileReporter": ("abt.sdk.reporting", "CallbackCompileReporter"),
    "CompileReporter": ("abt.sdk.reporting", "CompileReporter"),
    "ContextProvider": ("abt.contracts.protocols", "ContextProvider"),
    "ExposureDispatcher": ("abt.contracts.protocols", "ExposureDispatcher"),
    "Handler": ("abt.sdk.handlers", "Handler"),
    "HandlerContext": ("abt.sdk.handlers", "HandlerContext"),
    "SourceProvider": ("abt.contracts.protocols", "SourceProvider"),
    "agent": ("abt.sdk.agents", "agent"),
    "build_triggerer_runner": ("abt.sdk.watch", "build_triggerer_runner"),
    "build_watch_runner": ("abt.sdk.watch", "build_watch_runner"),
    "build_worker_runner": ("abt.sdk.watch", "build_worker_runner"),
    "compile": ("abt.sdk.operations", "compile"),
    "create": ("abt.sdk.operations", "create"),
    "discover": ("abt.sdk.operations", "discover"),
    "dispatch": ("abt.sdk.operations", "dispatch"),
    "extract_agents_from_module": ("abt.sdk.agents", "extract_agents_from_module"),
    "modify": ("abt.sdk.operations", "modify"),
    "route": ("abt.sdk.operations", "route"),
    "run": ("abt.sdk.operations", "run"),
    "test": ("abt.sdk.operations", "test"),
    "triggerer": ("abt.sdk.watch", "triggerer"),
    "use_compile_reporter": ("abt.sdk.reporting", "use_compile_reporter"),
    "watch": ("abt.sdk.watch", "watch"),
    "worker": ("abt.sdk.watch", "worker"),
}


def __getattr__(name: str) -> Any:
    try:
        module_name, attr = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module 'abt.sdk' has no attribute {name!r}") from None
    import importlib

    module = importlib.import_module(module_name)
    if name == "watch":
        # The submodule is callable (see abt.sdk.watch) and the import has already made it this attribute;
        # caching the bare function below would hide ``sdk.watch.worker`` and ``sdk.watch.InvokeApiConfig``.
        return module
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


if TYPE_CHECKING:
    from abt.contracts.protocols import (
        ContextProvider,
        ExposureDispatcher,
        SourceProvider,
    )
    from abt.sdk.agents import agent, extract_agents_from_module
    from abt.sdk.handlers import Handler, HandlerContext
    from abt.sdk.reporting import (
        CallbackCompileReporter,
        CompileReporter,
        use_compile_reporter,
    )
    # NOTE: abt.sdk.operations and abt.sdk.watch are intentionally NOT imported
    # here, even under TYPE_CHECKING. import-linter follows TYPE_CHECKING edges,
    # and abt.sdk is imported by abt.artifacts.compile; a static edge to
    # abt.sdk.operations (→ abt.commands.run) or abt.sdk.watch (→ abt.runner)
    # would make domain modules reach abt.commands/abt.runner and break the
    # import-linter contracts. They stay reachable only via the lazy
    # __getattr__ / _LAZY_EXPORTS path, which import-linter cannot follow.
