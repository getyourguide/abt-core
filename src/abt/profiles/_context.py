"""Process-wide active profile context variable.

Kept in ``abt.profiles`` (below the infra layer) so that infrastructure
modules such as ``abt.infra.approvals.resource`` can resolve profile
credentials without importing from the higher-level ``abt.runtime_context``.
"""

from __future__ import annotations

import contextvars

from abt.exceptions import ProfileError
from abt.profiles.models import ProfileTarget

_active_profile: contextvars.ContextVar[ProfileTarget | None] = contextvars.ContextVar(
    "abt_active_profile",
    default=None,
)


def get_profile() -> ProfileTarget:
    """Return the currently active :class:`~abt.profiles.models.ProfileTarget`.

    Raises :class:`~abt.exceptions.ProfileError` when no profile has been
    activated for the current context.
    """
    p = _active_profile.get()
    if p is None:
        raise ProfileError(
            "No active profile. Call activate_project(...) or initialize AgentBuildTool(project_root=...), "
            "or set_runtime() after load_profile().",
            code="E_NO_PROFILE",
        )
    return p


def active_profile_or_none() -> ProfileTarget | None:
    """Return the active profile when one is set, else ``None``.

    Used by compile cache keys and other paths that must not require a profile.
    """
    return _active_profile.get()
