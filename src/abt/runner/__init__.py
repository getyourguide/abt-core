"""Programmatic Python SDK for abt (dbt-style :class:`AbtRunner`).

Attributes are resolved lazily via :pep:`562` ``__getattr__`` so importing
:mod:`abt.runner` (or a caller that merely references the package) does not
eagerly pull in the full compile and run workflow.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

__all__ = [
    "AbtRunner",
    "AbtRunnerResult",
    "RunnerInvokeOptions",
    "parse_runner_cli_args",
]


_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "AbtRunner": ("abt.runner.core", "AbtRunner"),
    "AbtRunnerResult": ("abt.runner.core", "AbtRunnerResult"),
    "RunnerInvokeOptions": ("abt.runner.cli_args", "RunnerInvokeOptions"),
    "parse_runner_cli_args": ("abt.runner.cli_args", "parse_runner_cli_args"),
}


def __getattr__(name: str) -> Any:
    try:
        module_name, attr = _LAZY_EXPORTS[name]
    except KeyError:
        raise AttributeError(f"module 'abt.runner' has no attribute {name!r}") from None
    import importlib

    module = importlib.import_module(module_name)
    value = getattr(module, attr)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(list(globals().keys()) + list(_LAZY_EXPORTS.keys()))


if TYPE_CHECKING:
    from abt.runner.cli_args import RunnerInvokeOptions, parse_runner_cli_args
    from abt.runner.core import AbtRunner, AbtRunnerResult
