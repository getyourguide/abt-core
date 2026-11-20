"""LLM scaffolding behind ``abt create`` and ``abt modify``.

Callers import from this package. The submodules are its internals:

- ``spec``: what the model is told (layout spec, create/modify modes, system prompt)
- ``tools``: read-only exploration tools and path guards
- ``model``: the exploration loop and the structured plan call
- ``plan``: the plan schema and its validation into changes
- ``edits`` / ``stage``: exact-text edits, and the throwaway project copy plans are written to
- ``engine``: the generate, compile, repair loop (:func:`scaffold_from_prompt`)
"""

from __future__ import annotations

from abt.commands.scaffold.engine import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_TIMEOUT_SECONDS,
    ScaffoldResult,
    scaffold_from_prompt,
)
from abt.commands.scaffold.model import ModelUsage
from abt.commands.scaffold.plan import ScaffoldError
from abt.commands.scaffold.spec import CREATE, MODIFY, RESOURCE_DIRS, ScaffoldMode

__all__ = [
    "CREATE",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_TIMEOUT_SECONDS",
    "MODIFY",
    "RESOURCE_DIRS",
    "ModelUsage",
    "ScaffoldError",
    "ScaffoldMode",
    "ScaffoldResult",
    "scaffold_from_prompt",
]
