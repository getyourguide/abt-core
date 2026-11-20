"""Jinja callable for ``{{ source(...) }}``/``{{ upstream(...) }}`` workflow-node references.

Both freeze to their own literal call syntax at every Jinja render pass (compile-time or a
CLI ``-p``/``--prompt`` override) — a predecessor workflow node's output is never available
at any Jinja render pass, only once :func:`~abt.core.orchestrator.workflow_executor.execute_workflow`
has actually run it. The one real substitution happens later, via
:func:`~abt.core.compose.render_upstream_refs`'s regex, against the literal text this
callable reconstructs.
"""

from __future__ import annotations


class WorkflowRefPlaceholderCallable:
    """Freezes ``{{ <func_name>('name') }}`` back to its own literal call syntax."""

    def __init__(self, func_name: str) -> None:
        self._func_name = func_name

    def __call__(self, name: str) -> str:
        key = str(name or "").strip()
        if not key:
            raise ValueError(f"{self._func_name}() requires a non-empty name, got {name!r}")
        return f"{{{{ {self._func_name}('{key}') }}}}"
