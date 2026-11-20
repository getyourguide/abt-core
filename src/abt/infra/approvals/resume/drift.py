"""Drift detection and timeout lookup for the resume phase.

This module implements steps 3a–b of the resume contract (config-hash
drift detection and per-tool timeout enforcement).  It is deliberately
small, pure, and backend-agnostic — it operates only on the
:class:`~abt.infra.approvals.models.Approval` row, the resolved resource,
and the project manifest, never on a live adapter, agent, or checkpoint
backend.
"""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from abt.log import get_logger

if TYPE_CHECKING:
    from abt.infra.approvals.models import Approval
    from abt.infra.approvals.resource import ResolvedApprovalResource
    from abt.infra.approvals.store import ApprovalStore

log = get_logger(__name__)


async def check_config_drift(
    *,
    row: Approval,
    resolved: ResolvedApprovalResource,
    store: ApprovalStore,
) -> bool:
    """Verify ``row.config_hash`` matches the current resolved config.

    If the hash differs the row is marked expired and ``True`` is returned,
    signalling the caller to skip this row.  A matching (or empty) hash
    returns ``False`` and the resume phase continues.
    """
    from abt.infra.approvals.store import canonical_config_hash

    current_config_dict = resolved.config.model_dump()
    current_hash = canonical_config_hash(current_config_dict)
    if row.config_hash and row.config_hash != current_hash:
        log.warning(
            "[approvals] approval_id=%r config drift detected (hash mismatch); marking expired.",
            row.approval_id,
        )
        await asyncio.to_thread(store.mark_expired, row.approval_id)
        return True
    return False


def compute_age_seconds(row: Approval) -> float:
    """Return the age of *row* in seconds, using tz-aware UTC arithmetic.

    ``Approval.created_at`` is guaranteed tz-aware UTC at the model
    boundary (see :mod:`abt.infra.approvals.models`), so direct subtraction
    is safe regardless of the store backend.
    """
    return (datetime.now(tz=UTC) - row.created_at).total_seconds()


#: Default window before a pending row with ``handle=None`` is considered
#: wedged and transitioned to ``failed``.  1 h matches the default Slack /
#: Jira poll windows — long enough to survive a crash-restart replay loop
#: without wedging a thread forever.
_HANDLE_RECOVERY_DEFAULT_SECONDS = 3600.0
_ENV_HANDLE_RECOVERY = "ABT_APPROVALS_HANDLE_RECOVERY_SECONDS"


def get_handle_recovery_seconds() -> float:
    """Return the pending/``handle=None`` recovery window in seconds.

    Reads :data:`ABT_APPROVALS_HANDLE_RECOVERY_SECONDS` from the environment
    when set and positive; otherwise returns
    :data:`_HANDLE_RECOVERY_DEFAULT_SECONDS`.  Invalid / non-positive values
    log a warning and fall back to the default rather than crashing the
    resume phase.
    """
    raw = os.getenv(_ENV_HANDLE_RECOVERY)
    if not raw:
        return _HANDLE_RECOVERY_DEFAULT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        log.warning(
            "[approvals] %s=%r is not a float; using default %.0fs",
            _ENV_HANDLE_RECOVERY,
            raw,
            _HANDLE_RECOVERY_DEFAULT_SECONDS,
        )
        return _HANDLE_RECOVERY_DEFAULT_SECONDS
    if value <= 0:
        log.warning(
            "[approvals] %s must be > 0 (got %r); using default %.0fs",
            _ENV_HANDLE_RECOVERY,
            raw,
            _HANDLE_RECOVERY_DEFAULT_SECONDS,
        )
        return _HANDLE_RECOVERY_DEFAULT_SECONDS
    return value


def _tool_confirmation_policy(row: Approval, manifest: Any) -> Any | None:
    """Look up the resolved :class:`ConfirmationPolicy` behind *row*, or ``None``.

    ``row.workflow_name`` is the dispatch-scope name persisted on the approval row —
    since every dispatch target is an agent name , this resolves straight to ``manifest.agents``.
    """
    if manifest is None:
        return None
    agent = getattr(manifest, "agents", {}).get(row.workflow_name)
    if agent is None:
        return None
    tool_confs = getattr(agent, "tool_confirmations", {})
    return tool_confs.get(row.tool_name)


def get_approval_timeout_action(row: Approval, manifest: Any) -> str:
    """Return the tool's ``on_approval_timeout`` action ("deny"/"approve"), default "deny"."""
    policy = _tool_confirmation_policy(row, manifest)
    return getattr(policy, "on_approval_timeout", "deny") if policy is not None else "deny"


def get_approval_wait_timeout(row: Approval, manifest: Any) -> float | None:
    """Return the configured approval-wait timeout for the tool behind *row*.

    This is **only** the approval-wait budget — i.e. how long a pending
    approval row may sit before :mod:`abt.infra.approvals.resume.orchestrator`
    auto-denies it per ``on_approval_timeout``.  It is deliberately
    distinct from ``policy.execution_timeout`` (which wraps the tool body
    itself, measured post-approval) so the wall-clock a human spent
    deliberating in Slack / Jira never counts against the tool's own
    execution budget.

    Returns ``None`` when no manifest, workflow, agent, or tool policy is
    available — that is the documented "no approval timeout" signal
    (approval row waits forever, consistent with ``approval_timeout=None``).
    """
    policy = _tool_confirmation_policy(row, manifest)
    return getattr(policy, "approval_timeout", None) if policy is not None else None


def get_batch_wait_timeout(rows: list[Approval], manifest: Any) -> float | None:
    """Shared clock for one HITL batch: the MINIMUM of every member's finite
    configured ``approval_timeout``.

    ``None`` (wait forever) members don't shorten the clock; if every member
    is ``None`` the batch itself never times out. Each member still applies
    its OWN :func:`get_approval_timeout_action` when the shared clock fires —
    only the clock is unified, not the per-tool timeout *action*.
    """
    finite = [t for row in rows if (t := get_approval_wait_timeout(row, manifest)) is not None]
    return min(finite) if finite else None


__all__ = [
    "check_config_drift",
    "compute_age_seconds",
    "get_approval_timeout_action",
    "get_approval_wait_timeout",
    "get_batch_wait_timeout",
    "get_handle_recovery_seconds",
]
