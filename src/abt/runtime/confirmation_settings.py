"""Confirmation settings resolver — merges tool > project > env > framework defaults.

Scope is intentionally narrow: this module answers "which tools need
human approval on this agent, and with what policy?".  The orthogonal
question of "how long may the tool body itself run" is resolved by the
sibling :mod:`abt.runtime.tool_runtime_settings` module and never
touches this one — splitting at the resolver layer is the runtime
mirror of the model-layer split between
:class:`~abt.contracts.confirmation.ConfirmationPolicy` and
:class:`~abt.infra.tool_runtime.ToolRuntimePolicy`.

The cascade itself (:func:`~abt.runtime.effective_config.first_set`) and the
value coercers live in :mod:`abt.runtime.effective_config` — shared with the
tool-runtime twin so the 4-level merge is written once.
"""

from __future__ import annotations

from typing import Any, Literal

from abt.contracts.confirmation import ConfirmationPolicy
from abt.log import get_logger
from abt.runtime.agent_spec import ToolConfirmationSpec
from abt.runtime.effective_config import coerce_timeout_seconds, extract_defaults_mapping, first_set

_log = get_logger(__name__)

__all__ = ["resolve_tool_confirmations"]

_DEFAULT_APPROVAL_TIMEOUT: float | None = None
_DEFAULT_ON_APPROVAL_TIMEOUT: Literal["deny", "approve"] = "deny"
_DEFAULT_ON_MISSING_GATE: Literal["deny", "approve", "raise"] = "deny"


def _coerce_choice(value: Any, *, choices: tuple[str, ...], label: str) -> str | None:
    if value is None:
        return None
    s = str(value).strip().lower()
    if s in choices:
        return s
    _log.warning("Invalid %s value %r — expected %s; ignoring", label, value, " or ".join(repr(c) for c in choices))
    return None


def _project_defaults(project_confirmation: dict[str, Any] | None) -> dict[str, Any]:
    """Extract ``defaults`` sub-dict from the raw ``config.confirmation`` mapping."""
    return extract_defaults_mapping(project_confirmation, label="config.confirmation")


def resolve_tool_confirmations(
    *,
    agent_tool_confirmations: dict[str, ToolConfirmationSpec],
    project_confirmation: dict[str, Any] | None,
    confirmation_enabled: bool | None,
    confirmation_approval_timeout: float | None,
    confirmation_on_approval_timeout: str | None,
    confirmation_on_missing_gate: str | None,
) -> dict[str, ConfirmationPolicy]:
    """Return ``{tool_name: ConfirmationPolicy}`` for the middleware.

    Returns an empty dict when ``confirmation_enabled is False`` (global kill-switch).

    For each tool in ``agent_tool_confirmations`` where ``spec.confirmation_required`` is
    ``True``, build a :class:`~abt.contracts.confirmation.ConfirmationPolicy` by resolving each
    field with precedence::

        tool-level frontmatter > project defaults > env defaults > framework defaults

    Tools with ``confirmation_required: False`` are dropped from the result (explicit opt-out).
    """
    if confirmation_enabled is False:
        return {}

    if not agent_tool_confirmations:
        return {}

    proj = _project_defaults(project_confirmation)

    env_approval_timeout = coerce_timeout_seconds(confirmation_approval_timeout, label="approval_timeout")
    env_on_approval_timeout = _coerce_choice(
        confirmation_on_approval_timeout, choices=("deny", "approve"), label="on_approval_timeout"
    )
    env_on_missing_gate = _coerce_choice(
        confirmation_on_missing_gate, choices=("deny", "approve", "raise"), label="on_missing_gate"
    )

    proj_approval_timeout = coerce_timeout_seconds(proj.get("approval_timeout"), label="approval_timeout")
    proj_on_approval_timeout = _coerce_choice(
        proj.get("on_approval_timeout"), choices=("deny", "approve"), label="on_approval_timeout"
    )
    proj_on_missing_gate = _coerce_choice(
        proj.get("on_missing_gate"), choices=("deny", "approve", "raise"), label="on_missing_gate"
    )

    result: dict[str, ConfirmationPolicy] = {}
    for tool_name, spec in agent_tool_confirmations.items():
        if not spec.confirmation_required:
            continue  # explicit opt-out

        result[tool_name] = ConfirmationPolicy(
            approval_timeout=first_set(
                spec.approval_timeout,
                proj_approval_timeout,
                env_approval_timeout,
                _DEFAULT_APPROVAL_TIMEOUT,
            ),
            on_approval_timeout=first_set(
                spec.on_approval_timeout,
                proj_on_approval_timeout,
                env_on_approval_timeout,
                _DEFAULT_ON_APPROVAL_TIMEOUT,
            ),
            on_missing_gate=first_set(
                spec.on_missing_gate,
                proj_on_missing_gate,
                env_on_missing_gate,
                _DEFAULT_ON_MISSING_GATE,
            ),
        )

    return result
