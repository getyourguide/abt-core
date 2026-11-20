"""External-approval HITL infrastructure for ``abt dispatch``.

Entry points for adapter authors::

    from abt.infra.approvals import (
        BaseExternalApproval,
        ApprovalDecision,
        ApprovalPollResult,
        external_approval_for,
    )

Public re-exports kept minimal; import sub-modules directly when you need
internal helpers (store, gate, resume, …).
"""

from abt.infra.approvals.external_approval import BaseExternalApproval
from abt.infra.approvals.models import (
    Approval,
    ApprovalDecision,
    ApprovalMode,
    ApprovalPollResult,
    ApprovalStatus,
    AuthorizedApprovers,
    EmptyConfig,
    EmptyOptions,
)
from abt.infra.approvals.registry import external_approval_for

__all__ = [
    "Approval",
    "ApprovalDecision",
    "ApprovalMode",
    "ApprovalPollResult",
    "ApprovalStatus",
    "AuthorizedApprovers",
    "BaseExternalApproval",
    "EmptyConfig",
    "EmptyOptions",
    "external_approval_for",
]
