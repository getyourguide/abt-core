"""Bypass-mode resolution choke point.

Single function ``resolve_approval_mode`` that returns the effective
:class:`~abt.infra.approvals.models.ApprovalMode`.

Precedence: CLI flag > workflow YAML > project YAML > (DISABLED if
approvals not enabled, else NORMAL).
"""

from __future__ import annotations

from abt.infra.approvals.models import ApprovalMode

# Canonical string values accepted in YAML / CLI
_BYPASS_MAP = {
    "approve": ApprovalMode.BYPASS_APPROVE,
    "bypass_approve": ApprovalMode.BYPASS_APPROVE,
    "deny": ApprovalMode.BYPASS_DENY,
    "bypass_deny": ApprovalMode.BYPASS_DENY,
    "none": None,
    "false": None,
    "": None,
}


def _parse_bypass(value: str | None) -> ApprovalMode | None:
    if value is None:
        return None
    return _BYPASS_MAP.get(str(value).strip().lower())


def resolve_approval_mode(
    *,
    approvals_enabled: bool,
    cli_bypass: str | None = None,
    env_bypass: str | None = None,
    workflow_bypass: str | None = None,
    project_bypass: str | None = None,
) -> ApprovalMode:
    """Return the effective :class:`ApprovalMode` for this dispatch.

    Precedence (highest wins):
    1. CLI ``--bypass-approvals`` flag  (or ``ABT_BYPASS_APPROVALS`` env var)
    2. Workflow YAML ``approvals.bypass``
    3. Project ``abt.yaml`` ``approvals.bypass``
    4. DISABLED if ``approvals.enabled: false``, else NORMAL
    """
    # CLI / env are equivalent; CLI wins if both set
    effective_cli = cli_bypass or env_bypass
    for raw in (effective_cli, workflow_bypass, project_bypass):
        mode = _parse_bypass(raw)
        if mode is not None:
            return mode

    if not approvals_enabled:
        return ApprovalMode.DISABLED

    return ApprovalMode.NORMAL


__all__ = ["resolve_approval_mode"]
