"""Resolve agent timeout settings from middleware declarations."""

from __future__ import annotations

from typing import Any

from abt.exceptions import TimeoutConfigError
from abt.runtime.effective_config import _DEFAULT_HARD_GRACE_SECONDS, _extract_mw_value, coerce_timeout_seconds


def resolve_agent_timeouts(
    *,
    middleware_declarations: list[dict[str, Any]],
) -> tuple[float | None, float | None]:
    """Return (graceful_timeout_seconds, hard_timeout_seconds) from run_timeout middleware.

    hard_timeout_seconds = explicit hard value from middleware OR graceful + 60s.
    """
    raw_graceful = _extract_mw_value(middleware_declarations, "run_timeout", "graceful_timeout_seconds")
    graceful = coerce_timeout_seconds(raw_graceful)

    raw_hard = _extract_mw_value(middleware_declarations, "run_timeout", "hard_timeout_seconds")
    hard = coerce_timeout_seconds(raw_hard)

    if hard is None and graceful is not None:
        hard = graceful + _DEFAULT_HARD_GRACE_SECONDS
    if hard is not None and graceful is not None and hard < graceful:
        hard = graceful
    return graceful, hard


def validate_subagent_timeouts(
    *,
    parent_name: str,
    parent_hard_timeout_seconds: float | None,
    subagent_node_name: str,
    subagent_middleware_declarations: list[dict[str, Any]],
) -> None:
    sub_graceful, sub_hard = resolve_agent_timeouts(middleware_declarations=subagent_middleware_declarations)
    if parent_hard_timeout_seconds is None:
        return
    parent_hard = float(parent_hard_timeout_seconds)
    if sub_graceful is not None and float(sub_graceful) > parent_hard:
        raise TimeoutConfigError(
            f"Agent {subagent_node_name!r}: graceful_timeout_seconds={sub_graceful} "
            f"exceeds parent {parent_name!r} hard_timeout_seconds={parent_hard}. "
            f"Lower the subagent run_timeout middleware or raise the parent's.",
            hint="Subagents run inside the parent stream; they cannot outlive the parent's hard cap.",
        )
    if sub_hard is not None and float(sub_hard) > parent_hard:
        raise TimeoutConfigError(
            f"Agent {subagent_node_name!r}: hard_timeout_seconds={sub_hard} "
            f"exceeds parent {parent_name!r} hard_timeout_seconds={parent_hard}. "
            f"Lower the subagent run_timeout middleware or raise the parent's.",
            hint="Subagent hard caps are enforced indirectly via the parent's asyncio.wait_for.",
        )
