"""Authorization choke point: resolve_allowed_approvers.

Single function that resolves the effective ACL for a workflow approval:
  workflow override > resource default.
"""

from __future__ import annotations

from abt.infra.approvals.models import AuthorizedApprovers


def resolve_allowed_approvers(
    workflow_allowed: AuthorizedApprovers | None,
    resource_allowed: AuthorizedApprovers,
) -> AuthorizedApprovers:
    """Workflow override > resource default (override, not augment).

    If a workflow declares ``approvals.allowed_approvers:``, it completely
    replaces the resource-level default.  Augment mode (``mode: augment``) is not implemented.
    """
    return workflow_allowed if workflow_allowed is not None else resource_allowed


__all__ = ["resolve_allowed_approvers"]
