"""Single choke point for building the ``confirmation_gate`` for one dispatch.

Gate selection (bypass → external → memory fallback → TTY) lives only here, and both callers
(``commands/dispatch_run`` and ``commands/run.py``) share this code path, so they cannot drift apart.

Everything external to ``abt.infra`` is injected:

- ``workflow_approvals_raw`` / ``project_approvals_raw`` — already loaded dicts
  (callers that need YAML parsing do it upstream; this keeps ``abt.infra``
  free of upward imports per the import-linter contract).
- TTY fallback stays in the caller since ``CliConfirmationGate`` lives in
  ``abt.commands`` (downstream of ``abt.infra``).

The returned :class:`GateBuildResult` carries everything the caller needs for
the resume phase — no re-resolution of the resource anywhere else.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from abt.infra.approvals.bypass import resolve_approval_mode
from abt.infra.approvals.models import ApprovalMode
from abt.infra.approvals.thread_id import resolve_approval_thread_id
from abt.log import get_logger

if TYPE_CHECKING:
    from abt.infra.approvals.resource import ResolvedApprovalResource
    from abt.infra.approvals.store import ApprovalStore

log = get_logger(__name__)


@dataclass(frozen=True)
class GateBuildResult:
    """Result of :func:`build_confirmation_gate`.

    *gate* is ``None`` when approvals contribute no gate (caller may layer a
    TTY fallback on top). *resolved_resource* / *store* are only populated
    when an :class:`~abt.infra.approvals.gate.ExternalApprovalGate` was built.
    """

    gate: Any | None
    resolved_resource: ResolvedApprovalResource | None
    store: ApprovalStore | None
    approval_thread_id: str
    mode: ApprovalMode
    approvals_enabled: bool


def build_confirmation_gate(
    *,
    workflow_name: str,
    agent_name: str = "",
    workflow_approvals_raw: dict[str, Any] | None,
    project_approvals_raw: dict[str, Any] | None,
    checkpoint_backend: str,
    checkpoint_thread_id: str | None,
    project_root: str | Path,
    approvals_enabled_env: bool | None = None,
    approvals_default_env: str | None = None,
    bypass_env: str | None = None,
    cli_bypass: str | None = None,
    cli_thread_id: str | None = None,
    providers_dir: Path | None = None,
) -> GateBuildResult:
    """Build the confirmation gate for one dispatch.

    Precedence for enablement, bypass, and resource name matches the rest of
    the approvals subsystem (CLI > env > workflow > project).

    *providers_dir* should be the caller's already-resolved project providers
    directory (e.g. ``ProjectContext.providers_dir``, which respects a
    ``paths.providers`` override in ``abt.yaml``) — falls back to
    ``project_root / "providers"`` when the caller doesn't have one on hand.

    Returns a :class:`GateBuildResult` with ``gate=None`` when the caller
    should layer its own fallback (e.g. TTY).
    """
    from abt.infra.approvals.gate import AutoApproveGate, AutoDenyGate

    project_approvals = dict(project_approvals_raw or {})
    # Preserve the None ⇄ {} distinction: ``None`` = workflow YAML has no
    # ``approvals:`` block at all (explicit opt-out — skip external approvals
    # entirely, even if the project defines ``approvals.default``). An empty
    # but present block means "inherit everything from the project".
    workflow_opted_in: bool = workflow_approvals_raw is not None
    workflow_approvals = dict(workflow_approvals_raw or {})

    enabled = bool(project_approvals.get("enabled", False))
    if approvals_enabled_env is not None:
        enabled = approvals_enabled_env

    # env-level default overrides project.approvals.default (before resolution).
    # Applied on a copy so we do not mutate caller state.
    if approvals_default_env:
        project_approvals = {**project_approvals, "default": approvals_default_env}

    mode = resolve_approval_mode(
        approvals_enabled=enabled,
        cli_bypass=cli_bypass,
        env_bypass=bypass_env,
        workflow_bypass=workflow_approvals.get("bypass"),
        project_bypass=project_approvals.get("bypass"),
    )

    approval_thread_id = resolve_approval_thread_id(
        cli_thread_id=cli_thread_id,
        checkpoint_thread_id=checkpoint_thread_id,
        workflow_name=workflow_name,
    )

    # --- bypass short-circuits ---
    if mode == ApprovalMode.BYPASS_APPROVE:
        source = f"cli:{cli_bypass}" if cli_bypass else "workflow_or_project"
        return GateBuildResult(
            gate=AutoApproveGate(source=source),
            resolved_resource=None,
            store=None,
            approval_thread_id=approval_thread_id,
            mode=mode,
            approvals_enabled=enabled,
        )
    if mode == ApprovalMode.BYPASS_DENY:
        source = f"cli:{cli_bypass}" if cli_bypass else "workflow_or_project"
        return GateBuildResult(
            gate=AutoDenyGate(source=source),
            resolved_resource=None,
            store=None,
            approval_thread_id=approval_thread_id,
            mode=mode,
            approvals_enabled=enabled,
        )

    # --- workflow opt-out ---
    # When the workflow YAML has no ``approvals:`` block, skip the external
    # approval system entirely — don't fall back to ``project.approvals.default``.
    # The caller's TTY / ``on_missing_gate`` fallback handles confirmation-required
    # tools. Bypass modes above still win because they represent an explicit
    # global override from CLI/env/project config.
    if mode == ApprovalMode.NORMAL and not workflow_opted_in:
        return GateBuildResult(
            gate=None,
            resolved_resource=None,
            store=None,
            approval_thread_id=approval_thread_id,
            mode=mode,
            approvals_enabled=enabled,
        )

    # --- normal external path ---
    if mode == ApprovalMode.NORMAL and enabled:
        # memory backend + approvals enabled ⇒ fail closed, not open.
        # AutoDenyGate is deliberately used here (not None) so the CLI caller
        # cannot silently fall through to a TTY gate and auto-approve.
        if checkpoint_backend == "memory":
            log.warning(
                "[approvals] memory checkpoint backend + approvals enabled = state is lost on exit. "
                "Falling back to AutoDenyGate for confirmation_required tools. "
                "Set checkpoint.backend=sqlite in abt.yaml to use external approvals."
            )
            return GateBuildResult(
                gate=AutoDenyGate(
                    source="memory_backend_fallback",
                    reason="bypass:deny (memory-backend-fallback)",
                ),
                resolved_resource=None,
                store=None,
                approval_thread_id=approval_thread_id,
                mode=mode,
                approvals_enabled=enabled,
            )

        try:
            external_gate, resolved, store = _build_external_gate(
                workflow_name=workflow_name,
                agent_name=agent_name,
                workflow_approvals=workflow_approvals,
                project_approvals=project_approvals,
                approval_thread_id=approval_thread_id,
                project_root=Path(project_root),
                providers_dir=providers_dir,
            )
        except Exception as exc:
            # Fail closed: the workflow explicitly opted in to approvals
            # (``workflow_opted_in`` + ``enabled`` + ``NORMAL`` mode) and we
            # failed to build its gate.  Returning ``None`` here would let
            # the tool's ``on_missing_gate`` policy decide, and a tool that
            # sets ``on_missing_gate: approve`` would then auto-approve
            # every confirmation-required call for this dispatch.  Emit a
            # loud ``AutoDenyGate`` instead — the TTY fallback only fires
            # when no gate was requested in the first place.
            log.error(
                "[approvals] failed to build ExternalApprovalGate for workflow=%r: %s "
                "— failing closed with AutoDenyGate so ``on_missing_gate: approve`` "
                "cannot silently auto-approve.",
                workflow_name,
                exc,
                exc_info=True,
            )
            return GateBuildResult(
                gate=AutoDenyGate(
                    source="external_gate_build_failed",
                    reason=f"bypass:deny (external-gate-build-failed: {type(exc).__name__})",
                ),
                resolved_resource=None,
                store=None,
                approval_thread_id=approval_thread_id,
                mode=mode,
                approvals_enabled=enabled,
            )

        return GateBuildResult(
            gate=external_gate,
            resolved_resource=resolved,
            store=store,
            approval_thread_id=approval_thread_id,
            mode=mode,
            approvals_enabled=enabled,
        )

    # --- approvals disabled or no gate applicable ---
    return GateBuildResult(
        gate=None,
        resolved_resource=None,
        store=None,
        approval_thread_id=approval_thread_id,
        mode=mode,
        approvals_enabled=enabled,
    )


def _build_external_gate(
    *,
    workflow_name: str,
    agent_name: str = "",
    workflow_approvals: dict[str, Any],
    project_approvals: dict[str, Any],
    approval_thread_id: str,
    project_root: Path,
    providers_dir: Path | None = None,
) -> tuple[Any, ResolvedApprovalResource | None, ApprovalStore | None]:
    """Build an :class:`ExternalApprovalGate`, or return ``(None, None, None)``
    when no adapter is resolved (``on_unresolved`` sentinel path).

    Kept private — the public entrypoint is :func:`build_confirmation_gate`.
    """
    from abt.infra.approvals.gate import ExternalApprovalGate
    from abt.infra.approvals.resource import resolve_approval_resource
    from abt.infra.approvals.store import (
        canonical_config_hash,
        get_approval_store,
        store_spec_from_approvals,
        strip_secrets,
    )

    resolved = resolve_approval_resource(
        workflow_approvals=workflow_approvals,
        project_approvals=project_approvals,
        providers_dir=providers_dir if providers_dir is not None else project_root / "providers",
    )
    if resolved.adapter_cls is None:
        return None, None, None

    store_backend, store_config = store_spec_from_approvals(project_approvals)
    store = get_approval_store(project_root, backend=store_backend, config=store_config)
    config_dict = resolved.config.model_dump()
    config_hash = canonical_config_hash(config_dict)
    config_nonsecret_json = json.dumps(strip_secrets(config_dict), sort_keys=True)
    adapter_instance = resolved.adapter_cls()

    gate = ExternalApprovalGate(
        store=store,
        external_approval=adapter_instance,
        config=resolved.config,
        options=resolved.options,
        thread_id=approval_thread_id,
        workflow_name=workflow_name,
        agent_name=agent_name,
        resource_name=resolved.name,
        resource_type=resolved.type,
        config_nonsecret_json=config_nonsecret_json,
        config_hash=config_hash,
    )
    return gate, resolved, store


__all__ = ["GateBuildResult", "build_confirmation_gate"]
