"""Confirmation-gate construction for a dispatch.

Building the :class:`~abt.contracts.confirmation.ConfirmationGate` for a dispatch is a distinct
concern from resolving *what* is being dispatched (``resolution.py``) or running it
(``coordinator.py``): it has a sibling concept in ``abt.contracts.confirmation`` and a whole
``approvals/`` subsystem (``infra/approvals/dynamodb_store.py``) that this module is the
dispatch-side boundary.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from abt.context import VarCallable
from abt.contracts.sinks import RunOutputSink


def _render_agent_approvals_raw(raw: dict[str, Any], *, var_callable: VarCallable) -> dict[str, Any]:
    """Render ``{{ var(...) }}`` in an entry agent's raw ``approvals.options``.

    Mirrors the compile-time rendering ``workflow_wire._manifest_approvals_from_doc`` applies to
    workflow-level approvals. Agent-level approvals are stored raw at compile time (an agent isn't
    known to be an entry until dispatch), so this renders at dispatch time instead — non-strict, so
    an unresolved var degrades to the literal string rather than failing the run.
    """
    from abt.context.io_config_template import render_io_config_value

    rendered = dict(raw)
    options = rendered.get("options")
    if isinstance(options, dict):
        rendered["options"] = {k: render_io_config_value(v, var_callable=var_callable) for k, v in options.items()}
    return rendered


def _build_workflow_confirmation_gate(
    *,
    workflow_name: str,
    agent_name: str,
    wf_approvals_raw: dict[str, Any] | None,
    project_approvals: dict[str, Any],
    checkpoint_spec: Any,
    root: Path,
    providers_dir: Path | None,
    settings: Any,
    bypass_approvals: str | None,
    approval_thread_id: str | None,
    resolved_checkpoint_thread_id: str | None,
    output_sink: RunOutputSink | None,
) -> tuple[Any, Any]:
    """Build the confirmation gate for this dispatch.

    Falls back to an interactive :class:`CliConfirmationGate` when no
    approval mode resolved and stdin is a TTY. Returns ``(gate, gate_build)``
    — callers also read ``resolved_resource``/``store``/``approval_thread_id``/
    ``mode``/``approvals_enabled`` off ``gate_build``.
    """
    from abt.commands.run import CliConfirmationGate
    from abt.infra.approvals.gate_factory import build_confirmation_gate

    gate_build = build_confirmation_gate(
        workflow_name=workflow_name,
        agent_name=agent_name,
        workflow_approvals_raw=wf_approvals_raw,
        project_approvals_raw=project_approvals,
        checkpoint_backend=checkpoint_spec.backend,
        checkpoint_thread_id=resolved_checkpoint_thread_id,
        project_root=root,
        providers_dir=providers_dir,
        approvals_enabled_env=settings.approvals_enabled,
        approvals_default_env=settings.approvals_default,
        bypass_env=settings.bypass_approvals,
        cli_bypass=bypass_approvals,
        cli_thread_id=approval_thread_id,
    )
    confirmation_gate: Any = gate_build.gate
    if confirmation_gate is None and sys.stdin.isatty():
        confirmation_gate = CliConfirmationGate(sink=output_sink)
    return confirmation_gate, gate_build
