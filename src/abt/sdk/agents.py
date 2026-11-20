"""Python SDK helpers for defining agents in ``.py`` modules.

Thin re-export: the actual implementation lives in
:mod:`abt.runtime.agent_definitions` so that ``abt.artifacts`` (the
compiler) can use it without importing ``abt.sdk`` (see that module's
docstring for why the layering matters).
"""

from __future__ import annotations

from abt.runtime.agent_definitions import (
    _AGENT_MARKER,  # noqa: F401 — re-exported for abt.sdk._LAZY_EXPORTS
    agent,
    extract_agents_from_module,
)

__all__ = ["agent", "extract_agents_from_module"]
